#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Achadinhos: coletor automático dos dados da Meta. Só lê; nunca altera campanhas.

COMO USAR (coletor.py, meta_api.py e funil-achadinhos.html na mesma pasta)
  python coletor.py             coleta a cada INTERVALO_MIN minutos
  python coletor.py --painel    coleta e abre o painel em http://localhost:8765
  python coletor.py --uma-vez   faz uma coleta só e termina
  Variáveis de ambiente opcionais: INTERVALO_MIN (padrão 5), PORTA (padrão 8765).

CREDENCIAL
  Não existe senha nem token aqui. O módulo meta_api.py, fornecido à parte, deve ter
      get(caminho, params) -> dict com o JSON já lido da Meta
  e lançar exceção quando a chamada falhar. `caminho` vem sem barra no início, por
  exemplo "120251961002810379/insights". Os valores de `params` são sempre texto.

ESTRUTURA DO dados.json (sobrescrito a cada coleta que deu certo)
  Dinheiro em reais. Campos "pct_" e "ctr" em porcentagem: 1.5 quer dizer 1,5%.
  null = não dá para calcular ou a Meta não informou.

  versao            1
  atualizado_em     data e hora ISO da coleta, America/Sao_Paulo
  intervalo_min     minutos entre coletas
  data_hoje         "AAAA-MM-DD"
  conta             {id, nome}
  hoje              {MÉTRICAS} da campanha hoje
  ultimos_7_dias    {inicio, fim, MÉTRICAS}: hoje e os 6 dias anteriores; alcance sem repetir pessoas
  por_anuncio       [{id, nome, conjunto_id, MÉTRICAS}] de hoje
  por_hora          [{hora, MÉTRICAS}] de hoje; hora de 0 a 23, no fuso da conta.
                    alcance e frequencia sempre null (a Meta não informa por hora).
                    leads e paginas ficam null quando a Meta não os divide por hora.
  por_dia           [{data, MÉTRICAS}] da campanha. Relê os últimos 7 dias e guarda os antigos.
  por_dia_anuncio   [{data, id, nome, conjunto_id, MÉTRICAS}], do mesmo jeito
  estrutura         {campanha: {id, nome, status, status_efetivo, orcamento_dia, orcamento_total,
                      conjuntos: [{id, nome, status, status_efetivo, orcamento_dia, orcamento_total,
                        anuncios: [{id, nome, status, status_efetivo}]}]}}

  MÉTRICAS
    gasto, impressoes, alcance, frequencia, cpm
    cliques_todos, ctr_todos, cpc_todos   clicks, ctr e cpc da Meta: contam todo clique no anúncio
    cliques_link, ctr_link, cpc_link      só cliques no link: os que o painel usa
    paginas, leads                        landing_page_view e lead
    cpl, custo_pagina                     gasto / leads, gasto / paginas
    pct_clique_pagina, pct_pagina_lead    paginas / cliques_link, leads / paginas

historico.jsonl (uma linha por ciclo)
  {"em", "ok": true, "hoje": {...}, "ultimos_7_dias": {...}}
  {"em", "ok": false, "leitura": "qual leitura falhou", "erro": "..."}
  Se qualquer leitura falhar, o dados.json anterior fica como está.
"""
import json
import os
import re
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONTA = {"id": "act_2666012413864221", "nome": "ADS 2027"}
CAMPANHA_ID = "120251961002810379"
IG_ID = "17841467250146090"  # @achadinhosdanara.casa (conta comercial ligada a Pagina)
PASTA = Path(__file__).resolve().parent
DADOS = PASTA / "dados.json"
HISTORICO = PASTA / "historico.jsonl"
PAINEL = "funil-achadinhos.html"
CAMPOS = "spend,impressions,reach,frequency,clicks,ctr,cpc,cpm,actions"
POR_HORA = "hourly_stats_aggregated_by_advertiser_time_zone"
DIAS_GUARDADOS = 400

try:
    from zoneinfo import ZoneInfo
    FUSO = ZoneInfo("America/Sao_Paulo")
except Exception:  # Windows sem a lista de fusos; São Paulo é UTC-3 o ano todo
    FUSO = timezone(timedelta(hours=-3))


class FalhaLeitura(Exception):
    def __init__(self, leitura, erro):
        super().__init__(str(erro))
        self.leitura = leitura


def agora():
    return datetime.now(FUSO)


def limpa_erro(erro):
    """Tira do texto qualquer coisa que pareça credencial antes de registrar."""
    texto = f"{type(erro).__name__}: {erro}" if not isinstance(erro, FalhaLeitura) else str(erro)
    texto = re.sub(r"(access_token|appsecret_proof|client_secret)(['\"]?\s*[=:]\s*['\"]?)[^&\s'\"]+", r"\1\2***", texto, flags=re.I)
    texto = re.sub(r"(Bearer\s+)\S+", r"\1***", texto, flags=re.I)
    texto = re.sub(r"\bEAA[A-Za-z0-9]{10,}", "***", texto)
    return texto[:500]


# ---------- Leitura ----------
def ler(api, leitura, caminho, params):
    """Uma leitura simples, com o erro identificado."""
    try:
        r = api.get(caminho, params)
        if not isinstance(r, dict):
            raise ValueError("a resposta não veio no formato esperado")
        if r.get("error"):
            e = r["error"]
            raise ValueError(e.get("message", "erro da Meta") if isinstance(e, dict) else str(e))
        return r
    except Exception as e:
        raise FalhaLeitura(leitura, limpa_erro(e)) from None


def ler_lista(api, leitura, caminho, params):
    """Leitura de lista, seguindo as páginas pelo cursor."""
    itens, params = [], dict(params, limit="200")
    for _ in range(50):
        r = ler(api, leitura, caminho, params)
        if not isinstance(r.get("data"), list):
            raise FalhaLeitura(leitura, "a resposta veio sem a lista de dados")
        itens += r["data"]
        pag = r.get("paging") or {}
        cursor = (pag.get("cursors") or {}).get("after")
        if not pag.get("next") or not cursor:
            return itens
        params["after"] = cursor
    raise FalhaLeitura(leitura, "a lista tem páginas demais")


# ---------- Contas ----------
def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def razao(a, b, vezes=1, casas=2):
    return round(a / b * vezes, casas) if a is not None and b else None


def acao(linha, *tipos):
    """Valor do primeiro tipo encontrado. Não soma: os tipos de lead se repetem entre si."""
    valores = {a.get("action_type"): a.get("value") for a in linha.get("actions") or []}
    for t in tipos:
        if t in valores:
            return int(num(valores[t]))
    return 0


def metricas(linha):
    linha = linha or {}
    gasto, impressoes = round(num(linha.get("spend")), 2), int(num(linha.get("impressions")))
    todos, link = int(num(linha.get("clicks"))), acao(linha, "link_click")
    paginas, leads = acao(linha, "landing_page_view"), acao(linha, "lead", "offsite_conversion.fb_pixel_lead")
    freq = num(linha.get("frequency"))
    return {
        "gasto": gasto, "impressoes": impressoes, "alcance": int(num(linha.get("reach"))),
        "frequencia": round(freq, 2) if freq else None,
        "cpm": razao(gasto, impressoes, 1000),
        "cliques_todos": todos,
        "ctr_todos": round(num(linha["ctr"]), 2) if linha.get("ctr") else razao(todos, impressoes, 100),
        "cpc_todos": round(num(linha["cpc"]), 2) if linha.get("cpc") else razao(gasto, todos),
        "cliques_link": link, "ctr_link": razao(link, impressoes, 100), "cpc_link": razao(gasto, link),
        "paginas": paginas, "leads": leads,
        "cpl": razao(gasto, leads), "custo_pagina": razao(gasto, paginas),
        "pct_clique_pagina": razao(paginas, link, 100, 1), "pct_pagina_lead": razao(leads, paginas, 100, 1),
    }


def serie_hora(linhas, hoje):
    horas = []
    for l in linhas:
        m = re.match(r"(\d{1,2}):", str(l.get(POR_HORA, "")))
        if m:
            horas.append({"hora": int(m.group(1)), **metricas(l), "alcance": None, "frequencia": None})
    horas.sort(key=lambda x: x["hora"])
    # Há resultado no dia e nenhum nas horas: a Meta não dividiu. Melhor null do que um zero falso.
    for campo, custo in (("paginas", "custo_pagina"), ("leads", "cpl")):
        if hoje[campo] and not any(h[campo] for h in horas):
            for h in horas:
                h[campo] = h[custo] = h["pct_pagina_lead"] = None
                if campo == "paginas":
                    h["pct_clique_pagina"] = None
    return horas


def centavos(v):
    return round(num(v) / 100, 2) if v not in (None, "", "0", 0) else None


def item(x, orcamento=True):
    r = {"id": str(x["id"]), "nome": x.get("name") or "", "status": x.get("status") or "",
         "status_efetivo": x.get("effective_status") or x.get("status") or ""}
    if orcamento:
        r.update(orcamento_dia=centavos(x.get("daily_budget")), orcamento_total=centavos(x.get("lifetime_budget")))
    return r


def guarda_antigos(anteriores, novos, inicio, chave):
    """Junta os dias antigos já guardados com os 7 dias que acabaram de ser relidos."""
    limite = (datetime.fromisoformat(inicio) - timedelta(days=DIAS_GUARDADOS)).date().isoformat()
    velhos = [x for x in anteriores if isinstance(x, dict) and limite <= str(x.get("data", "")) < inicio]
    return sorted(velhos + novos, key=chave)


def anterior():
    try:
        d = json.loads(DADOS.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def coletar_instagram(api):
    """Le o perfil e os insights do Instagram. Se falhar, devolve None (o resto segue)."""
    try:
        perfil = ler(api, "instagram perfil", IG_ID, {"fields": "username,followers_count,media_count"})
        alcance = ler(api, "instagram alcance", IG_ID + "/insights", {"metric": "reach", "period": "day"})
        views = ler(api, "instagram views", IG_ID + "/insights", {"metric": "views", "period": "day", "metric_type": "total_value"})
        valores = ((alcance.get("data") or [{}])[0].get("values") or [])
        ultimo = valores[-1] if valores else {}
        views_data = (views.get("data") or [{}])[0]
        return {
            "usuario": perfil.get("username") or "",
            "seguidores": int(num(perfil.get("followers_count"))),
            "posts": int(num(perfil.get("media_count"))),
            "alcance_dia": ultimo.get("value"),
            "alcance_data": str(ultimo.get("end_time", ""))[:10] or None,
            "views_total": (views_data.get("total_value") or {}).get("value"),
        }
    except Exception:
        return None


def coletar_campanhas(api, hoje, inicio, anteriores):
    """TODAS as campanhas da conta (não só a principal): lista + métricas de hoje e de 7 dias.
    Se falhar, mantém o bloco anterior (ou lista vazia) — nunca derruba a coleta principal."""
    try:
        periodo = json.dumps({"since": inicio, "until": hoje})
        so_hoje = json.dumps({"since": hoje, "until": hoje})
        base = "id,name,status,effective_status"
        lista = ler_lista(api, "campanhas da conta", CONTA["id"] + "/campaigns", {"fields": base + ",daily_budget,lifetime_budget"})
        ins = CONTA["id"] + "/insights"
        campos_c = "campaign_id,campaign_name," + CAMPOS
        tot7 = ler_lista(api, "campanhas 7 dias", ins, {"fields": campos_c, "level": "campaign", "time_range": periodo})
        toth = ler_lista(api, "campanhas hoje", ins, {"fields": campos_c, "level": "campaign", "time_range": so_hoje})
        m7 = {str(l["campaign_id"]): metricas(l) for l in tot7}
        mh = {str(l["campaign_id"]): metricas(l) for l in toth}
        saida = []
        for c in lista:
            it = item(c)
            it["hoje"] = mh.get(it["id"], metricas(None))
            it["ultimos_7_dias"] = m7.get(it["id"], metricas(None))
            saida.append(it)
        ordem = {"ACTIVE": 0, "PAUSED": 1}
        saida.sort(key=lambda x: (ordem.get(x["status_efetivo"], 2), -x["hoje"]["gasto"]))
        return saida
    except Exception:
        return anteriores if isinstance(anteriores, list) else []


# ---------- Ciclo ----------
def coletar(api, intervalo):
    momento = agora()
    hoje, inicio = momento.date().isoformat(), (momento.date() - timedelta(days=6)).isoformat()
    periodo = json.dumps({"since": inicio, "until": hoje})
    so_hoje = json.dumps({"since": hoje, "until": hoje})
    insights = CAMPANHA_ID + "/insights"

    # 1. campanha: hoje e 7 dias (o total vem à parte para o alcance não repetir pessoas)
    dias = ler_lista(api, "campanha por dia", insights, {"fields": CAMPOS, "time_range": periodo, "time_increment": "1"})
    semana = ler_lista(api, "campanha em 7 dias", insights, {"fields": CAMPOS, "time_range": periodo})
    # 2. anúncios: hoje, junto com os 6 dias anteriores
    anuncios_dia = ler_lista(api, "anúncios", insights, {"fields": "ad_id,ad_name,adset_id," + CAMPOS, "level": "ad", "time_range": periodo, "time_increment": "1"})
    # 3. hoje, hora a hora
    horas = ler_lista(api, "por hora", insights, {"fields": CAMPOS, "time_range": so_hoje, "breakdowns": POR_HORA})
    # 4. estrutura
    base = "id,name,status,effective_status"
    campanha = ler(api, "campanha", CAMPANHA_ID, {"fields": base + ",daily_budget,lifetime_budget"})
    conjuntos = ler_lista(api, "conjuntos", CAMPANHA_ID + "/adsets", {"fields": base + ",daily_budget,lifetime_budget"})
    anuncios = ler_lista(api, "lista de anúncios", CAMPANHA_ID + "/ads", {"fields": base + ",adset_id"})

    try:
        por_dia = [{"data": l["date_start"], **metricas(l)} for l in dias]
        por_dia_anuncio = [{"data": l["date_start"], "id": str(l["ad_id"]), "nome": l.get("ad_name") or "", "conjunto_id": str(l.get("adset_id") or ""), **metricas(l)} for l in anuncios_dia]
        total_hoje = next(({k: v for k, v in d.items() if k != "data"} for d in por_dia if d["data"] == hoje), metricas(None))
        estrutura = item(campanha)
        estrutura["conjuntos"] = [{**item(c), "anuncios": [item(a, False) for a in anuncios if str(a.get("adset_id")) == str(c["id"])]} for c in conjuntos]
        velho = anterior()
        dados = {
            "versao": 1, "atualizado_em": agora().isoformat(timespec="seconds"), "intervalo_min": intervalo, "data_hoje": hoje, "conta": CONTA,
            "hoje": total_hoje,
            "ultimos_7_dias": {"inicio": inicio, "fim": hoje, **metricas(semana[0] if semana else None)},
            "por_anuncio": [{k: v for k, v in a.items() if k != "data"} for a in por_dia_anuncio if a["data"] == hoje],
            "por_hora": serie_hora(horas, total_hoje),
            "por_dia": guarda_antigos(velho.get("por_dia") or [], por_dia, inicio, lambda x: x["data"]),
            "por_dia_anuncio": guarda_antigos(velho.get("por_dia_anuncio") or [], por_dia_anuncio, inicio, lambda x: (x["data"], str(x.get("id")))),
            "estrutura": {"campanha": estrutura},
            "campanhas": coletar_campanhas(api, hoje, inicio, velho.get("campanhas")),
            "instagram": coletar_instagram(api),
        }
    except (KeyError, TypeError, AttributeError) as e:
        raise FalhaLeitura("montagem dos dados", limpa_erro(e)) from None
    return dados


def grava(dados):
    """Grava ao lado e troca de uma vez, para o painel nunca ler um arquivo pela metade."""
    tmp = DADOS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    for tentativa in range(10):
        try:
            os.replace(tmp, DADOS)
            return
        except PermissionError:  # Windows: o painel está lendo neste instante
            if tentativa == 9:
                raise
            time.sleep(0.2)


def registra(linha):
    with HISTORICO.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"em": agora().isoformat(timespec="seconds"), **linha}, ensure_ascii=False) + "\n")


def ciclo(api, intervalo):
    try:
        dados = coletar(api, intervalo)
        grava(dados)
        linha = {"ok": True, "hoje": dados["hoje"], "ultimos_7_dias": dados["ultimos_7_dias"]}
        aviso = f"ok | hoje: R$ {dados['hoje']['gasto']:.2f}, {dados['hoje']['leads']} Leads"
    except Exception as e:
        linha = {"ok": False, "leitura": getattr(e, "leitura", "gravação"), "erro": limpa_erro(e)}
        aviso = f"FALHOU ({linha['leitura']}): {linha['erro']} | dados anteriores mantidos"
    try:
        registra(linha)
    except OSError as e:
        aviso += f" | não consegui escrever o histórico: {e}"
    print(agora().strftime("%d/%m %H:%M:%S"), aviso, flush=True)
    return linha["ok"]


# ---------- Painel local (opcional) ----------
def abre_painel(porta):
    """Entrega só o painel e o dados.json, e só para este computador."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    arquivos = {"/": (PAINEL, "text/html"), "/" + PAINEL: (PAINEL, "text/html"), "/dados.json": ("dados.json", "application/json")}

    class Pedido(BaseHTTPRequestHandler):
        def do_GET(self):
            alvo = arquivos.get(self.path.split("?")[0])
            try:
                corpo = (PASTA / alvo[0]).read_bytes() if alvo else None
            except OSError:
                corpo = None
            if corpo is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", alvo[1] + "; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, *_):
            pass

    host = os.environ.get("PAINEL_HOST", "127.0.0.1")
    try:
        servidor = ThreadingHTTPServer((host, porta), Pedido)
    except OSError as e:
        print(f"Não consegui abrir o painel na porta {porta}: {e}", flush=True)
        return
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    print(f"Painel em http://{host}:{porta}", flush=True)
    if host == "127.0.0.1":
        try:
            webbrowser.open(f"http://localhost:{porta}")
        except Exception:
            pass


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        intervalo = float(os.environ.get("INTERVALO_MIN", "5").replace(",", "."))
        porta = int(os.environ.get("PORTA", "8765"))
        if not 1 <= intervalo <= 1440:
            raise ValueError
    except ValueError:
        sys.exit("INTERVALO_MIN deve ser um número de 1 a 1440, e PORTA um número inteiro.")
    intervalo = int(intervalo) if intervalo == int(intervalo) else intervalo
    try:
        import meta_api
    except ModuleNotFoundError as e:
        sys.exit("Falta o arquivo meta_api.py nesta pasta." if e.name == "meta_api" else f"O meta_api.py precisa do módulo {e.name}.")
    if "--uma-vez" in sys.argv:
        sys.exit(0 if ciclo(meta_api, intervalo) else 1)
    if "--painel" in sys.argv:
        abre_painel(porta)
    try:
        while True:
            comeco = time.monotonic()
            ciclo(meta_api, intervalo)
            time.sleep(max(1, intervalo * 60 - (time.monotonic() - comeco)))
    except KeyboardInterrupt:
        print("Coletor parado.")


if __name__ == "__main__":
    main()
