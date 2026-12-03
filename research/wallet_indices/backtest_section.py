"""Plain-Spanish report section for the walk-forward selection backtest (summary_backtest.json).

Used by build_html.py; `python backtest_section.py <report.html> [comentarios]` also splices the section into an
already rendered report (after the summary), replacing an earlier version of it.
"""
import html, json, math, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ext_kpis import WI  # noqa: E402

PATH = WI + '/summary_backtest.json'
SID = 'backtest_indices'
TITLE = 'Backtest: reglas actuales vs índice de Rentabilidad R'


def load():
    return json.load(open(PATH)) if os.path.exists(PATH) else None


def _pct(x, d=1):
    return '—' if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x * 100:.{d}f}%"


def _usd(x):
    return '—' if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+,.0f} $"


def body(S):
    sm, rows = S['summary'], S['rows']
    by = {(r['cutoff'], r['strategy']): r for r in rows}
    v = sm['R_vs_rules']
    head = ''.join(f"<tr><td>{n}</td><td>{sm[k]['wallets']:.1f}</td><td>{_pct(sm[k]['budget_hit'])}</td><td>{_pct(sm[k]['mean_ret'])}</td>"
                   f"<td>{_usd(sm[k]['budget_pnl_per_cut'])}</td></tr>" for k, n in (('rules', 'Reglas actuales (reconstruidas en cada fecha)'), ('R', 'Índice R (top 15)')))
    per = ''.join(f"<tr><td>{c}</td><td>{_usd(by[(c, 'rules')]['budget_pnl'])}</td><td>{_usd(by[(c, 'R')]['budget_pnl'])}</td>"
                  f"<td>{by[(c, 'rules')]['unresolved']}/{by[(c, 'R')]['unresolved']}</td></tr>" for c in S['cutoffs'])
    return (f'<div class="qnd"><b>En una frase:</b> con {len(S["cutoffs"])} fechas (≈3–4 independientes) R gana en {v["wins"]}, pierde en {v["losses"]} y empata en {v["ties"]}; '
            f'la diferencia media ({_usd(v["mean_diff"])} por fecha, error ± {abs(v["se_diff"] or 0):.0f} $) es ruido: ninguno es claramente mejor.</div>'
            f'<p>Cada fecha: se elige con lo que se sabía entonces y se copian los 30 días siguientes (2 min tarde, +1 ¢, &lt; 0.99, 5 acciones, presupuesto 400 $). '
            f'R = media de los rangos (0–1) de P&amp;L, ROI, retorno medio por apuesta y poca concentración de ganancias en 3 apuestas, sobre los últimos 90 días.</p>'
            f'<table><tr><th>Método</th><th>Wallets</th><th>Apuestas ganadas</th><th>Retorno medio/apuesta</th><th>P&amp;L con 400 $ (media por fecha)</th></tr>{head}</table>'
            f'<table><tr><th>Fecha</th><th>Reglas</th><th>R</th><th>Apuestas sin resolver (reglas/R)</th></tr>{per}</table>'
            f'<div class="qnd warn"><b>Ojo con:</b> (1) sesgo de selección: las wallets salen de los leaderboards, que incluyen a quien hoy va bien; (2) ruido: pocas fechas y solapadas; '
            f'(3) las apuestas aún sin resolver no cuentan, y en las últimas fechas las reglas tienen muchas más; (4) cada copia se mantiene hasta la resolución.</div>')


def build(S, sec, pct=None, num=None):
    sec(SID, TITLE, body(S))


def splice(path, commentable):
    S = load()
    doc = open(path, encoding='utf-8').read()
    title = TITLE
    box = (f'<div class="cbox"><label>Comentario sobre «{html.escape(title)}»</label><textarea data-cid="{SID}" placeholder="Escribe aquí tu comentario…"></textarea></div>' if commentable else '')
    section = f'<section id="{SID}"><h2>{title}</h2>{body(S)}{box}</section>'
    doc = re.sub(rf'<section id="{SID}">.*?</section>', '', doc, flags=re.S)
    i = doc.index('<section id="resumen">')
    j = doc.index('</section>', i) + len('</section>')
    doc = doc[:j] + section + doc[j:]
    doc = doc.replace('ampliado el 15 nov 2026 (métricas de copia y voto por mayoría)',
                      'ampliado el 15 nov 2026 (métricas de copia y voto por mayoría) y el 22 nov 2026 (backtest de selección)')
    open(path, 'w', encoding='utf-8').write(doc)
    print(path, len(doc))


if __name__ == '__main__':
    splice(sys.argv[1], len(sys.argv) > 2 and sys.argv[2] == 'comentarios')
