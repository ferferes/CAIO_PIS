import concurrent.futures
import gc
import inspect
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime
from zoneinfo import ZoneInfo

from banco import banco
from fontes.ache import coletar_ache
from fontes.cnb import coletar_cnb
from fontes.pci import coletar_pci
from opcoes import NIVEIS, UFS

_TZ_SP = ZoneInfo("America/Sao_Paulo")
_COLETA_LOCK = threading.Lock()


class EditalEncerradoError(ValueError):
    """Indica que o prazo de inscrição do edital já expirou."""


def _hoje_sp() -> date:
    return datetime.now(_TZ_SP).date()


def coleta_em_andamento() -> bool:
    return _COLETA_LOCK.locked()


def _limpar(texto: str, limite: int = 240) -> str:
    return " ".join((texto or "").split())[:limite]


def _normalizar_texto(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", (texto or "").casefold())
        if not unicodedata.combining(c)
    )


def _parse_prazo(prazo_str: str) -> date:
    texto = _limpar(prazo_str, 20)
    m_br = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", texto)
    if m_br:
        dia, mes, ano = map(int, m_br.groups())
        return date(ano, mes, dia)
    return date.fromisoformat(texto[:10])


def _chave_orgao_normalizada(orgao: str) -> str:
    texto = (orgao or "").strip()
    texto = re.sub(
        r"^(?:concurso(?:\s+p[úu]blico)?|processo\s+seletivo|edital(?:\s+de\s+abertura)?)\s+",
        "",
        texto,
        flags=re.IGNORECASE,
    )
    texto = re.split(
        r"\s+(?:abre|abrem|sai|saiu|realiza|lan[çc]a|retifica|retificam|reabre|tem|é\s+aberto)\b",
        texto,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    texto = re.sub(r"[-–]\s*[A-Z]{2}\b.*$", "", texto)
    texto = re.sub(r"\([A-Z]{2}\).*$", "", texto)
    texto = re.sub(r"\b20\d{2}(?:/20\d{2})?\b.*$", "", texto)

    texto = _normalizar_texto(texto)
    texto = re.sub(r"[^a-z0-9\s]", " ", texto)
    stop = {"de", "da", "do", "das", "dos", "e", "em", "para", "com", "estado", "municipal"}
    tokens = [t for t in texto.split() if t not in stop and len(t) > 1]
    return " ".join(tokens[:4])


def _sigla_orgao(orgao: str) -> str:
    m = re.match(r"^([A-Z]{2,10})\s*[-–]", (orgao or "").strip())
    return m.group(1).casefold() if m else ""


def normalizar_edital(item: dict, origem: str = "Coleta automática", exigir_prazo_futuro: bool = True) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Item inválido (não é dicionário).")

    titulo = _limpar(item.get("titulo"), 220)
    orgao = _limpar(item.get("orgao"), 180)
    uf = _limpar(item.get("uf"), 4).upper()
    nivel = _limpar(item.get("nivel"), 40)
    prazo_bruto = _limpar(item.get("prazo"), 20)
    url = _limpar(item.get("url"), 500)

    if not titulo or not orgao:
        raise ValueError("Título e órgão são obrigatórios.")
    if uf not in UFS:
        uf = "BR"
    if nivel not in NIVEIS:
        nivel = "Vários"
    try:
        dia = _parse_prazo(prazo_bruto)
    except ValueError as exc:
        raise ValueError(f"Prazo inválido ({prazo_bruto!r}).") from exc
    if exigir_prazo_futuro and dia < _hoje_sp():
        raise EditalEncerradoError(f"Prazo encerrado em {dia.isoformat()}.")
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"URL oficial inválida ({url!r}).")

    pdf_url = _limpar(item.get("edital_pdf_url"), 500)
    if pdf_url and not pdf_url.startswith(("http://", "https://")):
        pdf_url = ""

    return {
        "titulo": titulo,
        "orgao": orgao,
        "uf": uf,
        "localizacao": _limpar(item.get("localizacao"), 140),
        "nivel": nivel,
        "vagas": _limpar(item.get("vagas"), 80),
        "remuneracao": _limpar(item.get("remuneracao"), 120),
        "jornada": _limpar(item.get("jornada"), 120),
        "requisitos": _limpar(item.get("requisitos"), 420),
        "prazo": dia.isoformat(),
        "url": url,
        "edital_pdf_url": pdf_url,
        "origem": _limpar(item.get("origem") or origem, 100),
    }


def _buscar_existente(db, dados: dict):
    row = db.execute("SELECT * FROM concursos WHERE url = ?", (dados["url"],)).fetchone()
    if row:
        return row

    if dados["edital_pdf_url"]:
        row = db.execute(
            "SELECT * FROM concursos WHERE edital_pdf_url = ?",
            (dados["edital_pdf_url"],),
        ).fetchone()
        if row:
            return row

    chave_orgao = _chave_orgao_normalizada(dados["orgao"])
    sigla = _sigla_orgao(dados["orgao"])
    candidatos = db.execute(
        "SELECT * FROM concursos WHERE uf = ? AND prazo = ? AND exemplo = 0",
        (dados["uf"], dados["prazo"]),
    ).fetchall()
    for cand in candidatos:
        orgao_db = _chave_orgao_normalizada(cand["orgao"])
        if chave_orgao and orgao_db and (
            orgao_db == chave_orgao
            or orgao_db in chave_orgao
            or chave_orgao in orgao_db
        ):
            return cand
        if sigla and sigla == _sigla_orgao(cand["orgao"]):
            return cand
    return None


def _persistir_item(db, dados: dict, situacao: str) -> tuple[bool, int | None]:
    existente = _buscar_existente(db, dados)
    if existente is None:
        cur = db.execute(
            """INSERT INTO concursos
               (titulo, orgao, uf, localizacao, nivel, vagas, remuneracao, jornada,
                requisitos, prazo, url, edital_pdf_url, origem, situacao, exemplo)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
            (
                dados["titulo"],
                dados["orgao"],
                dados["uf"],
                dados["localizacao"],
                dados["nivel"],
                dados["vagas"],
                dados["remuneracao"],
                dados["jornada"],
                dados["requisitos"],
                dados["prazo"],
                dados["url"],
                dados["edital_pdf_url"],
                dados["origem"],
                situacao,
            ),
        )
        return True, cur.lastrowid

    novo_nivel = (
        dados["nivel"]
        if existente["nivel"] == "Vários" and dados["nivel"] != "Vários"
        else (existente["nivel"] or dados["nivel"])
    )
    nova_origem = (
        existente["origem"]
        if dados["origem"] in existente["origem"]
        else f"{existente['origem']} + {dados['origem']}"[:100]
    )
    db.execute(
        """UPDATE concursos SET
           localizacao = COALESCE(NULLIF(?, ''), localizacao),
           nivel = ?,
           vagas = COALESCE(NULLIF(?, ''), vagas),
           remuneracao = COALESCE(NULLIF(?, ''), remuneracao),
           jornada = COALESCE(NULLIF(?, ''), jornada),
           requisitos = COALESCE(NULLIF(?, ''), requisitos),
           edital_pdf_url = COALESCE(NULLIF(?, ''), edital_pdf_url),
           origem = ?,
           situacao = ?
           WHERE id = ?""",
        (
            dados["localizacao"],
            novo_nivel,
            dados["vagas"],
            dados["remuneracao"],
            dados["jornada"],
            dados["requisitos"],
            dados["edital_pdf_url"],
            nova_origem,
            situacao,
            existente["id"],
        ),
    )
    return False, existente["id"]


def importar_lote(itens: list[dict], origem: str = "Coleta automática", publicar: bool = True) -> dict:
    situacao = "Publicado" if publicar else "Em validação"
    inseridos = 0
    atualizados = 0
    encerrados = 0
    erros = []
    novos_ids = []

    with banco() as db:
        for idx, item in enumerate(itens, start=1):
            try:
                dados = normalizar_edital(item, origem=origem, exigir_prazo_futuro=True)
            except EditalEncerradoError:
                encerrados += 1
                continue
            except ValueError as exc:
                erros.append({"item": idx, "erro": str(exc)})
                continue

            novo, cid = _persistir_item(db, dados, situacao)
            if novo:
                inseridos += 1
                if cid is not None:
                    novos_ids.append(cid)
            else:
                atualizados += 1

    print(
        f"[IMPORTAR {origem}] recebidos={len(itens)} inseridos={inseridos} "
        f"atualizados={atualizados} encerrados={encerrados} erros={erros[:2]}",
        flush=True,
    )

    return {
        "origem": origem,
        "recebidos": len(itens),
        "inseridos": inseridos,
        "atualizados": atualizados,
        "encerrados_ignorados": encerrados,
        "erros": erros,
        "novos_ids": novos_ids,
    }


def _registrar_coleta(origem: str, encontrados: int, novos: int, pdfs: int, detalhes: str = "") -> None:
    agora = datetime.now(_TZ_SP).isoformat(timespec="seconds")
    candidatos = {
        "executado_em": agora,
        "origem": origem,
        "encontrados": encontrados,
        "novos": novos,
        "inseridos": novos,
        "pdfs_processados": pdfs,
        "status": "Concluída",
        "detalhes": _limpar(detalhes, 400),
    }
    with banco() as db:
        cols_tabela = [row["name"] for row in db.execute("PRAGMA table_info(coletas)").fetchall()]
        cols_usar = [c for c in cols_tabela if c in candidatos]
        placeholders = ",".join("?" for _ in cols_usar)
        valores = [candidatos[c] for c in cols_usar]
        db.execute(
            f"INSERT INTO coletas ({', '.join(cols_usar)}) VALUES ({placeholders})",
            valores,
        )


def ultima_coleta():
    with banco() as db:
        return db.execute("SELECT * FROM coletas ORDER BY id DESC LIMIT 1").fetchone()


def _perfil_combina(perfil, concurso) -> bool:
    if perfil["uf"] and concurso["uf"] != perfil["uf"]:
        return False
    if perfil["nivel"] and concurso["nivel"] not in (perfil["nivel"], "Vários"):
        return False
    termos = _normalizar_texto(perfil["q"]).split()
    if termos:
        alvo = _normalizar_texto(
            f"{concurso['titulo']} {concurso['orgao']} {concurso['requisitos']} {concurso['localizacao']}"
        )
        if not all(t in alvo for t in termos):
            return False
    return True


def _formatar_mensagem_telegram(c, prefixo: str = "Novo concurso compatível com seu perfil:") -> str:
    linhas = [
        f"📢 {prefixo}",
        f"- {c['titulo']}",
        f"- Órgão: {c['orgao']} ({c['uf']} · {c['nivel']})",
    ]
    if c["vagas"]:
        linhas.append(f"- Vagas: {c['vagas']}")
    if c["remuneracao"]:
        linhas.append(f"- Remuneração: {c['remuneracao']}")
    if c["localizacao"]:
        linhas.append(f"- Local: {c['localizacao']}")
    if c["jornada"]:
        linhas.append(f"- Jornada: {c['jornada']}")
    linhas.append(f"- Inscrições até: {c['prazo']}")
    if c["requisitos"]:
        linhas.append(f"- Detalhes/Requisitos: {c['requisitos'][:180]}")
    linhas.append(f"- Página do concurso: {c['url']}")
    if c["edital_pdf_url"]:
        linhas.append(f"- Edital (PDF): {c['edital_pdf_url']}")
    return "\n".join(linhas)


def notificar_novos_concursos(concurso_ids: list[int]) -> int:
    if not concurso_ids:
        return 0
    token = os.getenv("TEL_TOKEN", "").strip()
    if not token:
        return 0

    try:
        import telebot
    except ImportError:
        return 0

    bot = telebot.TeleBot(token)
    enviados = 0
    hoje_str = _hoje_sp().isoformat()

    with banco() as db:
        perfis = db.execute(
            "SELECT * FROM perfis WHERE avisos_telegram = 1 AND telegram_chat_id IS NOT NULL"
        ).fetchall()
        if not perfis:
            return 0
        placeholders = ",".join("?" for _ in concurso_ids)
        concursos = db.execute(
            f"SELECT * FROM concursos WHERE id IN ({placeholders}) AND situacao = 'Publicado' AND prazo >= ?",
            (*concurso_ids, hoje_str),
        ).fetchall()

        for c in concursos:
            for p in perfis:
                if not _perfil_combina(p, c):
                    continue
                chat_id = p["telegram_chat_id"]
                ja_enviado = db.execute(
                    "SELECT 1 FROM notificacoes_enviadas WHERE concurso_id = ? AND chat_id = ?",
                    (c["id"], chat_id),
                ).fetchone()
                if ja_enviado:
                    continue
                try:
                    bot.send_message(
                        chat_id,
                        _formatar_mensagem_telegram(c),
                        disable_web_page_preview=True,
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO notificacoes_enviadas (concurso_id, chat_id, enviado_em) VALUES (?,?,?)",
                        (c["id"], chat_id, datetime.now(_TZ_SP).isoformat(timespec="seconds")),
                    )
                    enviados += 1
                except Exception:
                    continue
    return enviados


def _enviar_catalogo_para_perfis(perfis) -> int:
    if not perfis:
        return 0
    token = os.getenv("TEL_TOKEN", "").strip()
    if not token:
        return 0

    try:
        import telebot
    except ImportError:
        return 0

    bot = telebot.TeleBot(token)
    enviados = 0
    hoje_str = _hoje_sp().isoformat()

    with banco() as db:
        concursos = db.execute(
            "SELECT * FROM concursos WHERE situacao = 'Publicado' AND exemplo = 0 AND prazo >= ? ORDER BY prazo, id",
            (hoje_str,),
        ).fetchall()

        for p in perfis:
            chat_id = p["telegram_chat_id"]
            if not chat_id:
                continue
            for c in concursos:
                if not _perfil_combina(p, c):
                    continue
                ja_enviado = db.execute(
                    "SELECT 1 FROM notificacoes_enviadas WHERE concurso_id = ? AND chat_id = ?",
                    (c["id"], chat_id),
                ).fetchone()
                if ja_enviado:
                    continue
                try:
                    bot.send_message(
                        chat_id,
                        _formatar_mensagem_telegram(
                            c, prefixo="Novo concurso aberto compatível com seu perfil:"
                        ),
                        disable_web_page_preview=True,
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO notificacoes_enviadas (concurso_id, chat_id, enviado_em) VALUES (?,?,?)",
                        (c["id"], chat_id, datetime.now(_TZ_SP).isoformat(timespec="seconds")),
                    )
                    enviados += 1
                    time.sleep(0.15)
                except Exception:
                    continue
    return enviados


def notificar_catalogo_para_chat(chat_id: int) -> int:
    with banco() as db:
        perfis = db.execute(
            "SELECT * FROM perfis WHERE avisos_telegram = 1 AND telegram_chat_id = ?",
            (chat_id,),
        ).fetchall()
    return _enviar_catalogo_para_perfis(perfis)


def notificar_catalogo_para_perfil(perfil_id: str) -> int:
    with banco() as db:
        perfis = db.execute(
            "SELECT * FROM perfis WHERE id = ? AND avisos_telegram = 1 AND telegram_chat_id IS NOT NULL",
            (perfil_id,),
        ).fetchall()
    return _enviar_catalogo_para_perfis(perfis)


def _extrair_lista_itens(retorno) -> list[dict]:
    if isinstance(retorno, list):
        return [x for x in retorno if isinstance(x, dict)]
    if isinstance(retorno, tuple) and retorno:
        for elem in retorno:
            if isinstance(elem, list):
                return [x for x in elem if isinstance(x, dict)]
    if isinstance(retorno, dict):
        for chave in ("itens", "concursos", "resultados", "dados", "items"):
            val = retorno.get(chave)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        for val in retorno.values():
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _chamar_coletor_com_timeout(fn, limite: int, enriquecer: int, baixar_pdf: bool, timeout_seg: int = 25) -> list[dict]:
    params = inspect.signature(fn).parameters
    kwargs = {}
    if "limite" in params:
        kwargs["limite"] = limite
    if "enriquecer" in params:
        kwargs["enriquecer"] = enriquecer
    if "baixar_pdf" in params:
        kwargs["baixar_pdf"] = baixar_pdf
    if "pdf" in params:
        kwargs["pdf"] = baixar_pdf

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn, **kwargs)
    try:
        res = future.result(timeout=timeout_seg)
        return _extrair_lista_itens(res)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def executar_coleta_completa(
    limite_pci: int = 12,
    limite_ache: int = 8,
    limite_cnb: int = 8,
    baixar_pdf: bool = True,
    publicar: bool = True,
) -> dict:
    if not _COLETA_LOCK.acquire(blocking=False):
        return {"status": "em_andamento"}

    try:
        print("[COLETA] Iniciando varredura...", flush=True)
        itens_pci = []
        itens_ache = []
        itens_cnb = []
        pdfs_analisados = 0
        detalhes = []

        try:
            print("[COLETA] Coletando PCI...", flush=True)
            itens_pci = _chamar_coletor_com_timeout(
                coletar_pci,
                limite=limite_pci,
                enriquecer=2,
                baixar_pdf=baixar_pdf,
                timeout_seg=30,
            )
            pdfs_analisados += sum(1 for i in itens_pci if i.get("edital_pdf_url"))
            detalhes.append(f"PCI: {len(itens_pci)}")
            print(f"[COLETA] PCI OK ({len(itens_pci)})", flush=True)
        except concurrent.futures.TimeoutError:
            detalhes.append("PCI timeout (30s)")
            print("[COLETA] PCI TIMEOUT (30s)", flush=True)
        except Exception as exc:
            detalhes.append(f"PCI indisponível ({exc.__class__.__name__})")
            print(f"[COLETA] PCI ERRO: {exc.__class__.__name__}: {exc}", flush=True)
        finally:
            gc.collect()

        try:
            print("[COLETA] Coletando Ache Concursos...", flush=True)
            itens_ache = _chamar_coletor_com_timeout(
                coletar_ache,
                limite=limite_ache,
                enriquecer=0,
                baixar_pdf=False,
                timeout_seg=25,
            )
            pdfs_analisados += sum(1 for i in itens_ache if i.get("edital_pdf_url"))
            detalhes.append(f"Ache: {len(itens_ache)}")
            print(f"[COLETA] Ache OK ({len(itens_ache)})", flush=True)
        except concurrent.futures.TimeoutError:
            detalhes.append("Ache timeout (25s)")
            print("[COLETA] Ache TIMEOUT (25s) - pulando para CNB", flush=True)
        except Exception as exc:
            detalhes.append(f"Ache indisponível ({exc.__class__.__name__})")
            print(f"[COLETA] Ache ERRO: {exc.__class__.__name__}: {exc}", flush=True)
        finally:
            gc.collect()

        try:
            print("[COLETA] Coletando Concursos no Brasil...", flush=True)
            itens_cnb = _chamar_coletor_com_timeout(
                coletar_cnb,
                limite=limite_cnb,
                enriquecer=1,
                baixar_pdf=baixar_pdf,
                timeout_seg=25,
            )
            pdfs_analisados += sum(1 for i in itens_cnb if i.get("edital_pdf_url"))
            detalhes.append(f"CNB: {len(itens_cnb)}")
            print(f"[COLETA] CNB OK ({len(itens_cnb)})", flush=True)
        except concurrent.futures.TimeoutError:
            detalhes.append("CNB timeout (25s)")
            print("[COLETA] CNB TIMEOUT (25s)", flush=True)
        except Exception as exc:
            detalhes.append(f"CNB indisponível ({exc.__class__.__name__})")
            print(f"[COLETA] CNB ERRO: {exc.__class__.__name__}: {exc}", flush=True)
        finally:
            gc.collect()

        res_pci = importar_lote(itens_pci, origem="PCI Concursos", publicar=publicar)
        res_ache = importar_lote(itens_ache, origem="Ache Concursos", publicar=publicar)
        res_cnb = importar_lote(itens_cnb, origem="Concursos no Brasil", publicar=publicar)

        total_encontrados = len(itens_pci) + len(itens_ache) + len(itens_cnb)
        total_novos = res_pci["inseridos"] + res_ache["inseridos"] + res_cnb["inseridos"]
        todos_novos_ids = res_pci["novos_ids"] + res_ache["novos_ids"] + res_cnb["novos_ids"]

        print("[COLETA] Finalizada:", "; ".join(detalhes), flush=True)
        _registrar_coleta(
            origem="Web + PDF Amplo (PCI, Ache Concursos, Concursos no Brasil)",
            encontrados=total_encontrados,
            novos=total_novos,
            pdfs=pdfs_analisados,
            detalhes="; ".join(detalhes),
        )

        notificados = 0
        if publicar and todos_novos_ids:
            notificados = notificar_novos_concursos(todos_novos_ids)

        gc.collect()

        return {
            "status": "concluida",
            "encontrados": total_encontrados,
            "novos": total_novos,
            "atualizados": res_pci["atualizados"] + res_ache["atualizados"] + res_cnb["atualizados"],
            "encerrados_ignorados": (
                res_pci["encerrados_ignorados"]
                + res_ache["encerrados_ignorados"]
                + res_cnb["encerrados_ignorados"]
            ),
            "pdfs_processados": pdfs_analisados,
            "notificados_telegram": notificados,
            "detalhes": detalhes,
        }
    finally:
        _COLETA_LOCK.release()