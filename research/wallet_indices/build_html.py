"""Builds the Spanish narrative dashboard for the two composite wallet indices (analysis only)."""
import json, os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from ext_kpis import WI  # noqa: E402
import json, sys, html, math
import pandas as pd

out_path, commentable = sys.argv[1], (len(sys.argv) > 2 and sys.argv[2] == 'comentarios')
B = json.load(open(WI + '/summary_base.json'))
L = json.load(open(WI + '/summary_lean.json'))

def pct(x, d=1):
    return '—' if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x*100:.{d}f}%"
def num(x, d=2):
    return '—' if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.{d}f}"

def corr_color(v):
    if v is None: return '#eee'
    a = min(1, abs(v)); return f"rgba(200,60,60,{a:.2f})" if v > 0 else f"rgba(60,100,200,{a:.2f})"

LABEL = dict(pnl='P&L del período', top3='Concentración top-3', gini='Gini de ganancias', kurt='Curtosis de retornos',
             mean_ret='Retorno medio por apuesta', roi='ROI', bets_wk='Apuestas/semana', active_days='Días activos (%)',
             markets='Mercados distintos', recency='Días desde la última apuesta')

def heatmap(sp, labels=None, small=False):
    labels = labels or LABEL; keys = list(sp.keys())
    h = [f'<table class="hm{" small" if small else ""}"><tr><th></th>' + ''.join(f'<th class="rot"><div>{labels[k]}</div></th>' for k in keys) + '</tr>']
    for r in keys:
        h.append(f'<tr><th>{labels[r]}</th>' + ''.join(
            f'<td style="background:{corr_color(sp[r][c])}" title="{labels[r]} vs {labels[c]}: {sp[r][c]:+.2f}">{"" if small else f"{sp[r][c]:+.2f}"}</td>' for c in keys) + '</tr>')
    return ''.join(h) + '</table>'

def grid_table(S, metric='roi_eq'):
    G = pd.DataFrame(S['grid']); rs = sorted(G.r.unique()); as_ = sorted(G.a.unique())
    base = S['base']['roi_eq']
    h = ['<table class="grid"><tr><th>R ≥ \\ A ≥</th>' + ''.join(f'<th>{a:.2f}</th>' for a in as_) + '</tr>']
    for r in rs:
        cells = []
        for a in as_:
            row = G[(G.r == r) & (G.a == a)].iloc[0]
            v, n = row[metric], row['avg_n']
            if n < 5 or v is None or (isinstance(v, float) and math.isnan(v)):
                cells.append('<td class="na">·</td>'); continue
            diff = v - base
            col = f"rgba(40,160,80,{min(1, abs(diff)/0.03):.2f})" if diff > 0 else f"rgba(210,70,70,{min(1, abs(diff)/0.03):.2f})"
            mark = ' near40' if 35 <= n <= 45 else ''
            cells.append(f'<td class="g{mark}" style="background:{col}" title="R≥{r:.2f} A≥{a:.2f}: {n:.1f} wallets/fecha, ROI medio {v*100:.2f}%">{v*100:.1f}</td>')
        h.append(f'<tr><th>{r:.2f}</th>' + ''.join(cells) + '</tr>')
    return ''.join(h) + '</table>'

def ic_table():
    rows = []
    for k, lab in [('s_pnl', 'P&L'), ('s_top3', 'Baja concentración (top-3 invertido)'), ('s_mean_ret', 'Retorno medio por apuesta'), ('s_roi', 'ROI'),
                   ('s_bets_wk', 'Apuestas/semana'), ('s_active_days', 'Días activos'), ('s_markets', 'Mercados distintos'), ('s_recency', 'Recencia (invertida)'),
                   ('R', '<b>Índice de Rentabilidad (base)</b>'), ('A', '<b>Índice de Actividad (base)</b>')]:
        p = B['pred'][k]; cls = 'pos' if p['mean_ic'] > 0.03 else ('neg' if p['mean_ic'] < -0.03 else '')
        rows.append(f"<tr><td>{lab}</td><td class='{cls}'>{p['mean_ic']:+.3f}</td><td>{p['positive_folds']} de {p['folds']}</td></tr>")
    p = L['pred']['R']; rows.append(f"<tr><td><b>Rentabilidad «ligero» (ROI + retorno medio)</b></td><td class='pos'>{p['mean_ic']:+.3f}</td><td>{p['positive_folds']} de {p['folds']}</td></tr>")
    p = L['pred']['A']; rows.append(f"<tr><td><b>Actividad «ligero» (apuestas/sem + días activos)</b></td><td>{p['mean_ic']:+.3f}</td><td>{p['positive_folds']} de {p['folds']}</td></tr>")
    return '<table class="t"><tr><th>Componente / índice</th><th>Correlación de rangos media con el ROI de los 30 días siguientes</th><th>Fechas con correlación positiva</th></tr>' + ''.join(rows) + '</table>'

def wf_table(S):
    w = pd.DataFrame(S['wf']); rows = []
    for x in w.itertuples():
        better = x.roi_sel > x.roi_all
        rows.append(f"<tr><td>{x.cutoff}</td><td>{x.r:.2f} / {x.a:.2f}</td><td>{x.n} de {x.n_all}</td><td class='{'pos' if better else 'neg'}'>{pct(x.roi_sel)}</td><td>{pct(x.roi_all)}</td><td>{pct(x.hit_sel,0)}</td><td>{pct(x.hit_all,0)}</td></tr>")
    tot = (f"<tr class='tot'><td>Media</td><td></td><td>{w.n.mean():.0f}</td><td>{pct(w.roi_sel.mean(),2)}</td><td>{pct(w.roi_all.mean(),2)}</td>"
           f"<td>{pct(w.hit_sel.mean(),0)}</td><td>{pct(w.hit_all.mean(),0)}</td></tr>")
    return ('<table class="t"><tr><th>Fecha de corte</th><th>Umbrales elegidos con el pasado (R / A)</th><th>Wallets elegidas</th><th>ROI medio elegidas (30 d siguientes)</th>'
            '<th>ROI medio de todas</th><th>% elegidas con ROI &gt; 0</th><th>% todas con ROI &gt; 0</th></tr>' + ''.join(rows) + tot + '</table>'), w

wfB_html, wB = wf_table(B); wfL_html, wL = wf_table(L)
C = B['coll']
vif_rows = ''.join(f"<tr><td>{LABEL[k]}</td><td class='{'neg' if v >= 5 else ''}'>{v:.1f}</td></tr>" for k, v in C['vif_all'].items())
pca_R = C['pca_R']; pca_A = C['pca_A']
latest = B['latest'][:40]
latest_rows = ''.join(f"<tr><td>{i+1}</td><td><code>{x['wallet']}</code></td><td>{x['R']:.2f}</td><td>{x['A']:.2f}</td><td>{pct(x['roi'])}</td><td>{pct(x['top3'],0)}</td><td>{x['bets_wk']:.1f}</td></tr>" for i, x in enumerate(latest))
elig = B['eligible_per_cutoff']

sections = []
def sec(sid, title, body):
    box = (f'<div class="cbox"><label>Comentario sobre «{html.escape(title)}»</label><textarea data-cid="{sid}" placeholder="Escribe aquí tu comentario…"></textarea></div>' if commentable else '')
    sections.append(f'<section id="{sid}"><h2>{title}</h2>{body}{box}</section>')

sec('resumen', 'Resumen', f"""
<p class="lead">Probé tus dos índices compuestos (<b>Rentabilidad</b> y <b>Actividad</b>, cada uno de 0 a 1) sobre las {B['universe_wallets']} wallets que tenemos con historia completa ({B['positions']:,} posiciones), simulando cómo habrían elegido wallets en el pasado y midiendo qué hicieron esas wallets <b>en los 30 días siguientes</b>. Es solo análisis: nada de esto está conectado a la selección del bot.</p>
<div class="kpis">
<div class="kpi"><span>{pct(wB.roi_sel.mean(),1)}</span>ROI medio a 30 días de las ~{wB.n.mean():.0f} wallets elegidas por los índices (umbrales fijados solo con el pasado)</div>
<div class="kpi"><span>{pct(wB.roi_all.mean(),1)}</span>ROI medio a 30 días de <b>todas</b> las wallets elegibles (~{wB.n_all.mean():.0f})</div>
<div class="kpi"><span>{int((wB.roi_sel > wB.roi_all).sum())} de {len(wB)}</span>fechas en las que la selección por índices batió a «todas»</div>
<div class="kpi"><span>{B['pred']['R']['mean_ic']:+.2f}</span>correlación media del índice de Rentabilidad con el ROI siguiente (0 = sin poder predictivo)</div>
</div>
<p><b>Conclusión honesta:</b> con estos datos, ninguno de los dos índices, tal como los definimos, ayuda a elegir mejores wallets que simplemente quedarse con todas las que ya pasan los filtros actuales. Elegir ~40 por índices dio de media <b>{pct(wB.roi_sel.mean(),1)}</b> frente a <b>{pct(wB.roi_all.mean(),1)}</b> de todas. Dos componentes salen incluso al revés de lo esperado: el <b>P&L</b> y la <b>penalización por concentración</b> predicen (débilmente) <i>peor</i> resultado el mes siguiente.</p>
<p>Una versión «ligera» (Rentabilidad = ROI + retorno medio por apuesta; Actividad = apuestas/semana + días activos) sí tiene una correlación positiva pequeña ({L['pred']['R']['mean_ic']:+.2f}, positiva en {L['pred']['R']['positive_folds']} de {L['pred']['R']['folds']} fechas), pero al elegir ~40 wallets solo empata con «todas» ({pct(wL.roi_sel.mean(),2)} frente a {pct(wL.roi_all.mean(),2)}). Además la diseñé después de ver los resultados, así que hay que tomarla como una pista, no como una prueba.</p>
<p><b>Nuevo (14 nov, tarde):</b> amplié la Rentabilidad a 25 KPIs y les apliqué PCA (sección «Más índices de rentabilidad y PCA»). La calidad general (PC1) tampoco predice; el edge frente al precio, el payoff y el segundo componente (perfil asimétrico: payoff alto, más volátil) sí apuntan bien, pero eligiendo la métrica sin mirar el futuro el resultado vuelve a empatar con «todas».</p>
<p><b>Mi recomendación:</b> no conectar estos índices a la selección todavía. Si queremos un filtro sobre índices, el candidato es el «ligero», pero antes hay que probarlo con un universo de wallets sin sesgo de supervivencia (ver Limitaciones).</p>
""")

import backtest_section
_BT = backtest_section.load()
if _BT:
    backtest_section.build(_BT, sec)

sec('metodo', 'Cómo lo medí', f"""
<ul>
<li><b>Universo:</b> las {B['universe_wallets']} wallets de la base de historia del bot (wallet_history), con posiciones hasta el {B['data_end']}. Solo cuentan apuestas de al menos 1 USD.</li>
<li><b>Fechas de corte:</b> {len(B['cutoffs'])}, cada 15 días entre el {B['cutoffs'][0]} y el {B['cutoffs'][-1]}. En cada una calculo los KPIs con las apuestas de los <b>{B['form_days']} días anteriores</b> que ya estaban cerradas antes de esa fecha (nada del futuro).</li>
<li><b>Elegibles:</b> wallets con al menos {B['min_bets']} apuestas cerradas en esa ventana: de {min(elig.values())} a {max(elig.values())} según la fecha.</li>
<li><b>Resultado que se mide:</b> el ROI de las apuestas que cada wallet abrió en los <b>{B['out_days']} días siguientes</b> (si abrió al menos 5). Comparo el ROI medio por wallet (todas pesan igual, como cuando las copiamos con tamaño fijo) y el porcentaje de wallets con ROI positivo.</li>
<li><b>Escala 0–1:</b> cada KPI se convierte en su percentil dentro de la fecha (0 = peor, 1 = mejor; en las penalizaciones se invierte). El índice es la media de sus KPIs, reescalada a 0–1 en cada fecha.</li>
<li><b>Solo walk-forward:</b> los umbrales se eligen en cada fecha usando <i>solo</i> las fechas anteriores (con la condición de elegir entre 30 y 50 wallets de media) y se aplican a la fecha siguiente.</li>
</ul>""")

sec('kpis', 'Los KPIs de cada índice', """
<div class="two"><div><h3>Índice de Rentabilidad</h3><ol>
<li><b>P&L del período</b>: ganancia total en USD en la ventana.</li>
<li><b>Concentración de ganancias</b> (penalización): qué parte de las ganancias viene de las 3 mejores apuestas. También medí el Gini de las ganancias y la curtosis de los retornos como alternativas.</li>
<li><b>Retorno medio por apuesta</b>: media de ganancia/coste de cada apuesta (acotado entre −100% y +1000%).</li>
<li><b>ROI</b>: ganancia total / coste total.</li></ol></div>
<div><h3>Índice de Actividad</h3><ol>
<li><b>Apuestas por semana</b>.</li>
<li><b>Días activos</b>: % de días de la ventana con al menos una apuesta.</li>
<li><b>Mercados distintos</b> en los que apostó.</li>
<li><b>Recencia</b> (penalización): días desde su última apuesta.</li></ol></div></div>""")

sec('colinealidad', 'Colinealidad: qué KPIs miden lo mismo', f"""
<p>Correlación de rangos (Spearman) entre KPIs, juntando todas las fechas. Rojo = se mueven juntos; azul = en sentido contrario.</p>
{heatmap(C['spearman'])}
<ul>
<li><b>ROI y retorno medio por apuesta</b> son casi lo mismo ({C['spearman']['roi']['mean_ret']:+.2f}). Bastaría con uno, o asumir que juntos pesan doble.</li>
<li><b>Apuestas/semana y mercados distintos</b> son prácticamente idénticos ({C['spearman']['bets_wk']['markets']:+.2f}; VIF ≈ {C['vif_all']['bets_wk']:.0f} y {C['vif_all']['markets']:.0f}, por encima de 5 ya es redundante). Hay que quitar uno.</li>
<li><b>La concentración está mezclada con la actividad:</b> quien apuesta mucho tiene, por pura estadística, ganancias menos concentradas (top-3 vs apuestas/semana {C['spearman']['top3']['bets_wk']:+.2f}). Así, la penalización por concentración dentro de Rentabilidad en realidad premia la actividad.</li>
<li>Las tres medidas de concentración no coinciden entre sí (top-3 vs Gini {C['conc_alt']['top3_gini']:+.2f}, top-3 vs curtosis {C['conc_alt']['top3_kurt']:+.2f}): elegir una u otra cambia el ranking.</li>
<li>Los dos índices están poco correlacionados entre sí ({C['corr_RA']:+.2f}), así que sí miden cosas distintas.</li>
</ul>
<div class="two"><div><h3>VIF (todos los KPIs de ambos índices)</h3><table class="t"><tr><th>KPI</th><th>VIF</th></tr>{vif_rows}</table></div>
<div><h3>Componentes principales</h3>
<p>Rentabilidad: el primer componente explica el {pct(pca_R['explained'][0],0)} de la variación y el segundo el {pct(pca_R['explained'][1],0)}. El primero es «P&L + ROI + retorno medio»; el segundo es casi solo la concentración.</p>
<p>Actividad: el primero explica el {pct(pca_A['explained'][0],0)}, sobre todo volumen (apuestas/semana y mercados); el segundo ({pct(pca_A['explained'][1],0)}) es recencia y días activos.</p></div></div>""")

sec('prediccion', '¿Predice algo cada KPI?', f"""
<p>Para cada fecha calculé la correlación de rangos entre la puntuación (0–1) y el ROI de los 30 días siguientes, y la promedié. Por encima de +0.05 ya sería una señal útil; cerca de 0 no hay señal.</p>
{ic_table()}
<p>Solo el <b>ROI</b> y el <b>retorno medio por apuesta</b> apuntan en la dirección correcta, y con poca fuerza. El P&L, la baja concentración, el volumen de mercados y la recencia apuntan al revés.</p>""")

sec('rejilla', 'Rejilla de umbrales (dentro de muestra)', f"""
<p>Cada celda es el ROI medio a 30 días (en %) de las wallets con R ≥ fila y A ≥ columna, promediado en todas las fechas. Verde = mejor que tomar todas ({pct(B['base']['roi_eq'],1)}); rojo = peor. Las celdas con borde grueso eligen entre 35 y 45 wallets de media (tu objetivo de ~40). <b>Ojo:</b> esta vista mira todas las fechas a la vez, así que la mejor celda es optimista; la cifra honesta es la de la sección siguiente.</p>
{grid_table(B)}
<p>Las mejores celdas con unas 40 wallets rondan el {pct(B['grid_near40'][0]['roi_eq'],1)} (por ejemplo R ≥ {B['grid_near40'][0]['r']:.2f} y A ≥ {B['grid_near40'][0]['a']:.2f}, {B['grid_near40'][0]['avg_n']:.0f} wallets de media), apenas por encima del {pct(B['base']['roi_eq'],1)} de todas, y eso sabiendo de antemano qué funcionó.</p>""")

sec('walkforward', 'Walk-forward: la prueba honesta', f"""
<h3>Índices base (4 + 4 KPIs)</h3>{wfB_html}
<h3>Índices «ligeros» (exploratorios)</h3>{wfL_html}
<p>Con los índices base, la selección pierde contra «todas» en {len(wB) - int((wB.roi_sel > wB.roi_all).sum())} de {len(wB)} fechas, aunque acierta algo más en el porcentaje de wallets con ROI positivo ({pct(wB.hit_sel.mean(),0)} frente a {pct(wB.hit_all.mean(),0)}). Es decir, elige wallets algo más estables pero que ganan menos. La versión ligera empata.</p>""")

if 'ext' in B:
    X = B['ext']; XL = X['labels']; xp = X['pca']; xw = X['wf']
    T = pd.DataFrame(xw['table']).set_index('name'); M = pd.DataFrame(xw['meta']); F = pd.DataFrame(xw['folds'])
    DEF = dict(
        pnl='Ganancia total en USD.', roi='Ganancia total / coste total.', mean_ret='Media de ganancia/coste por apuesta.',
        median_ret='Mediana de ganancia/coste por apuesta.', top3='Parte de las ganancias que viene de las 3 mejores apuestas (menos es mejor).',
        sharpe_bet='Retorno medio / desviación de los retornos por apuesta.', sharpe_day='Igual, con el ROI de cada día.',
        sortino_day='Como el Sharpe diario, pero solo penaliza los días negativos.', max_dd='Peor caída de la curva de ganancias acumuladas, en % del capital usado (menos es mejor).',
        calmar='ROI / máximo drawdown.', profit_factor='Ganancias brutas / pérdidas brutas (USD).', payoff='Ganancia media de las apuestas ganadoras / pérdida media de las perdedoras (en %).',
        expectancy_r='Acierto × payoff − fallo: lo que se espera ganar por unidad arriesgada.', win_rate='% de apuestas con ganancia.',
        edge_price='Tasa de acierto menos el precio medio pagado (la probabilidad implícita): acierta más de lo que el precio decía.',
        edge_low='Edge vs precio solo en apuestas a menos de 0.30.', edge_mid='Edge vs precio entre 0.30 y 0.70.', edge_high='Edge vs precio por encima de 0.70 (favoritos).',
        pos_weeks='% de semanas con ganancia.', pos_months='% de meses con ganancia.', vol_week_roi='Desviación del ROI semanal (menos es mejor).',
        std_month_roi='Desviación del ROI mensual (menos es mejor).', tail_ratio='Percentil 95 / |percentil 5| de los retornos: colas buenas frente a malas.',
        omega='Suma de retornos positivos / suma de retornos negativos (por apuesta, en %).', kelly_growth='Crecimiento logarítmico máximo apostando una fracción fija de la banca (óptimo de Kelly).')
    kpi_rows = ''.join(f"<tr><td>{XL[k]}</td><td>{DEF[k]}</td><td>{pct(X['coverage'][k],0)}</td></tr>" for k in X['kpis'])
    expl = xp['explained']; mx = max(expl)
    scree = ''.join(f"<div class='bar'><span style='width:{v/mx*100:.0f}%'></span><em>PC{i+1}: {v*100:.1f}%</em></div>" for i, v in enumerate(expl[:8]))
    LD = pd.DataFrame(xp['loadings'], index=['PC1', 'PC2', 'PC3', 'PC4']).T
    def top_load(pc, n=5):
        s = LD[pc].sort_values()
        pos = ', '.join(f"{XL[k]} ({v:+.2f})" for k, v in s[::-1].head(n).items()); neg = ', '.join(f"{XL[k]} ({v:+.2f})" for k, v in s.head(n).items())
        return pos, neg
    p1, n1 = top_load('PC1'); p2, n2 = top_load('PC2'); p3, n3 = top_load('PC3')
    def wf_rows():
        rows = []
        for nm, r in T.iterrows():
            lab = nm if nm.startswith('PC') else XL.get(nm, nm)
            strong = nm.startswith('PC')
            rows.append(f"<tr{' class=hl' if strong else ''}><td>{lab}</td><td class='{'pos' if r.mean_ic > 0.05 else ('neg' if r.mean_ic < -0.05 else '')}'>{r.mean_ic:+.3f}</td><td>{int(r.pos_folds)} de {int(r.folds)}</td><td>{pct(r.top_roi)}</td><td>{int(r.beats_all)} de {int(r.folds)}</td></tr>")
        return ''.join(rows)
    meta_rows = ''.join(f"<tr><td>{m.cutoff}</td><td>{XL.get(m.chosen, m.chosen)}</td><td class='{'pos' if m.top_roi > m.roi_all else 'neg'}'>{pct(m.top_roi)}</td><td>{pct(m.roi_all)}</td></tr>" for m in M.itertuples())
    pc2 = T.loc['PC2']; pc1 = T.loc['PC1']; ep = T.loc['edge_price']; po = T.loc['payoff']
    hm_ext = heatmap({k: X['spearman'][k] for k in X['kpis']}, XL, small=True)
    sec('mas_indices', 'Más índices de rentabilidad y PCA', f"""
<p>Amplié la Rentabilidad de 4 a {len(X['kpis'])} KPIs, todos calculados con las apuestas cerradas de cada wallet en los 90 días anteriores a cada fecha. Los convertí a percentiles (1 = mejor) y les apliqué PCA para ver cuántas cosas distintas miden de verdad. Después comprobé con walk-forward si los componentes predicen el ROI de los 30 días siguientes.</p>
<h3>Los KPIs</h3>
<table class="t"><tr><th>KPI</th><th>Qué mide</th><th>Wallets-fecha con dato</th></tr>{kpi_rows}</table>
<p class="note">Cuando falta un dato (por ejemplo, el edge en un rango de precio con menos de 5 apuestas), se pone a la mitad (percentil 0.5).</p>
<h3>Correlaciones entre los {len(X['kpis'])} KPIs</h3>
{hm_ext}
<div class="qnd"><b>Qué nos dice:</b> la mayoría de estos KPIs son el mismo número con otro nombre. Sharpe por apuesta, Omega, crecimiento Kelly, retorno medio y esperanza correlacionan entre 0.92 y 0.98; ROI y profit factor 0.91. Añadir más métricas «de calidad» no añade información nueva.</div>
<h3>PCA: cuánta variación explica cada componente</h3>
<div class="scree">{scree}</div>
<div class="qnd"><b>Qué nos dice:</b> un solo componente explica el {pct(expl[0],0)} de todo; el segundo, el {pct(expl[1],0)}, y a partir del tercero cada uno aporta menos del 8%. En la práctica, estos {len(X['kpis'])} KPIs se resumen en dos o tres ejes.</div>
<h3>Qué es cada componente</h3>
<p class="note">Los pesos son sobre puntuaciones donde 1 = mejor: en volatilidad, drawdown y concentración, una puntuación alta significa <i>poca</i> volatilidad, drawdown o concentración. Por eso un peso negativo en «Volatilidad ROI semanal» quiere decir que ese componente va con <i>más</i> volatilidad.</p>
<table class="t"><tr><th>Componente</th><th>Mi lectura</th><th>Pesa a favor</th><th>Pesa en contra</th></tr>
<tr><td><b>PC1</b> ({pct(expl[0],0)})</td><td><b>Calidad general del edge</b>: gana más de lo que arriesga, por casi cualquier medida.</td><td>{p1}</td><td>{n1}</td></tr>
<tr><td><b>PC2</b> ({pct(expl[1],0)})</td><td><b>Perfil asimétrico (apuestas baratas con premio grande)</b>: payoff alto y colas a favor, pero con más volatilidad, caídas más hondas y ganancias más concentradas; acierta menos y su P&L total es menor.</td><td>{p2}</td><td>{n2}</td></tr>
<tr><td><b>PC3</b> ({pct(expl[2],0)})</td><td><b>Favoritos con acierto</b>: buen edge comprando caro (>0.70), retorno mediano y tasa de acierto altos, a costa de payoff y de estabilidad.</td><td>{p3}</td><td>{n3}</td></tr></table>
<h3>Walk-forward: ¿predicen algo?</h3>
<p>En cada fecha el PCA se ajusta <b>solo con las fechas anteriores</b> y se aplica a la fecha actual (sin fuga de información). Para cada puntuación mido la correlación de rangos con el ROI de los 30 días siguientes y el ROI medio de las 40 mejores wallets por esa puntuación, frente a todas las elegibles ({pct(xw['roi_all'],1)} de media).</p>
<table class="t"><tr><th>Puntuación</th><th>Correlación media con el ROI siguiente</th><th>Fechas con correlación positiva</th><th>ROI medio de las 40 mejores</th><th>Fechas en que las 40 mejores baten a todas</th></tr>{wf_rows()}</table>
<div class="qnd"><b>Qué nos dice:</b> <b>PC1</b> (calidad general) casi no predice ({pc1.mean_ic:+.2f}; sus 40 mejores dieron {pct(pc1.top_roi)} frente a {pct(xw['roi_all'])}). Lo que sí apunta bien es más concreto: <b>PC2</b> ({pc2.mean_ic:+.2f}; positivo en {int(pc2.pos_folds)} de {int(pc2.folds)} fechas; sus 40 mejores {pct(pc2.top_roi)}, batiendo a todas en {int(pc2.beats_all)} de {int(pc2.folds)}), el <b>edge vs precio</b> ({ep.mean_ic:+.2f}; positivo en {int(ep.pos_folds)} de {int(ep.folds)}) y el <b>payoff</b> ({po.mean_ic:+.2f}; sus 40 mejores batieron a todas en {int(po.beats_all)} de {int(po.folds)} fechas). Al revés funcionan el P&L, la concentración, la tasa de acierto bruta y el edge en favoritos: las wallets que ganan mucho apostando a lo seguro rinden peor después.</div>
<h3>La prueba más exigente: elegir el KPI sin mirar el futuro</h3>
<p>Lo anterior compara {len(T)} puntuaciones a la vez y es fácil que alguna salga bien por suerte. Así que en cada fecha elegí la puntuación que mejor había funcionado <i>hasta entonces</i> (solo con fechas cuyo resultado ya se conocía) y la apliqué.</p>
<table class="t"><tr><th>Fecha</th><th>Puntuación elegida con el pasado</th><th>ROI de sus 40 mejores</th><th>ROI de todas</th></tr>{meta_rows}</table>
<div class="qnd"><b>Qué nos dice:</b> con esa regla honesta el resultado empata con tomar todas ({pct(M.top_roi.mean(),2)} frente a {pct(M.roi_all.mean(),2)}; gana en {int((M.top_roi > M.roi_all).sum())} de {len(M)} fechas). Al principio elegía cosas sin sentido (máximo drawdown) y sólo en las últimas fechas converge al payoff, que entonces sí gana. Es una pista, no una prueba.</div>
<div class="qnd warn"><b>Sesgo de selección:</b> todas las wallets están aquí porque hoy pasan los filtros, así que el «todas» ya es un grupo bueno y las diferencias son pequeñas. Además las fechas se solapan (30 días cada 15). Con datos así, una correlación de 0.17 mantenida en 11 fechas es interesante, pero no suficiente para cambiar la selección.</div>
<p><b>Recomendación:</b> no conectar nada todavía. Si queremos probar algo, que sea en shadow y como desempate: <b>edge vs precio</b> y <b>payoff</b> (o PC2, que los resume), nunca P&L ni tasa de acierto. Ojo: PC2 favorece wallets más volátiles y concentradas, que son más difíciles de copiar con retraso; habría que vigilar el drawdown. Y empezar a guardar fotos diarias del leaderboard sin filtrar para repetir esto sin sesgo.</p>
""")

import os as _os
sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import copy_section
_CS = copy_section.load()
if _CS:
    copy_section.build(_CS, sec, pct, num)

sec('ranking', 'Ranking actual (índices base, última fecha)', f"""
<p>Las 40 primeras por Rentabilidad en el corte del {B['cutoffs'][-1]}, como referencia. No es una recomendación de copia.</p>
<table class="t"><tr><th>#</th><th>Wallet</th><th>R</th><th>A</th><th>ROI 90 d</th><th>Top-3</th><th>Apuestas/sem</th></tr>{latest_rows}</table>""")

sec('limitaciones', 'Limitaciones', """
<ul>
<li><b>Sesgo de supervivencia:</b> las 99 wallets están en la base porque <i>hoy</i> pasan los filtros de 30 días. Por eso todas parecen rentables después (≈75% con ROI positivo) y es más difícil que un índice las distinga. Para una prueba limpia hacen falta fotos del leaderboard tomadas en cada fecha pasada.</li>
<li><b>Fechas solapadas:</b> cortes cada 15 días con ventanas de 30 días: las fechas no son independientes, y 10–12 fechas es poco.</li>
<li><b>Solo apuestas cerradas</b> en la ventana de formación; las abiertas al corte no cuentan.</li>
<li>El ROI de una wallet no es el nuestro: copiamos con retraso, tamaño fijo y otro precio.</li>
</ul>""")

sec('siguientes', 'Siguientes pasos propuestos', """
<ol>
<li>Ampliar el universo: guardar cada día una foto del leaderboard completo (sin filtrar) para poder repetir esto sin sesgo dentro de 1–2 meses.</li>
<li>Si quieres un índice ya: probar en shadow solo el «ligero» de Rentabilidad (ROI + retorno medio) como desempate, sin cambiar los filtros actuales.</li>
<li>Rehacer la concentración como métrica relativa al número de apuestas (por ejemplo, top-3 frente a lo esperado con N apuestas) para separarla de la actividad.</li>
</ol>""")

comment_js = """
<div id="cbar"><button onclick="exportC()">Exportar comentarios</button> <span id="cstat"></span></div>
<script>
const KEY='wallet_indices_comentarios';
const saved=JSON.parse(localStorage.getItem(KEY)||'{}');
document.querySelectorAll('textarea[data-cid]').forEach(t=>{t.value=saved[t.dataset.cid]||'';t.addEventListener('input',()=>{saved[t.dataset.cid]=t.value;localStorage.setItem(KEY,JSON.stringify(saved));document.getElementById('cstat').textContent='Guardado en este navegador';});});
function exportC(){let md='# Comentarios — Índices compuestos\\n\\n';document.querySelectorAll('section').forEach(s=>{const t=s.querySelector('textarea');if(t&&t.value.trim())md+='## '+s.querySelector('h2').textContent+'\\n\\n'+t.value.trim()+'\\n\\n';});
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([md],{type:'text/markdown'}));a.download='comentarios_indices.md';a.click();}
</script>""" if commentable else ''

css = """body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#222;line-height:1.5}
h1{font-size:26px;margin-bottom:4px}h2{border-bottom:2px solid #eee;padding-bottom:4px;margin-top:36px}.sub{color:#666}
.lead{font-size:17px}.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:16px 0}.kpi{background:#f6f7f9;border-radius:8px;padding:12px;font-size:13px;color:#444}
.kpi span{display:block;font-size:24px;font-weight:700;color:#111;margin-bottom:4px}.two{display:grid;grid-template-columns:1fr 1fr;gap:24px}
table{border-collapse:collapse;font-size:13px;margin:10px 0}.t td,.t th{border:1px solid #ddd;padding:4px 8px;text-align:left}.t th{background:#f3f3f3}
.pos{color:#167a3a;font-weight:600}.neg{color:#b42318;font-weight:600}.tot td{font-weight:700;background:#fafafa}
.hm td{width:52px;height:30px;text-align:center;border:1px solid #fff;font-size:11px}.hm th{font-size:11px;text-align:right;padding-right:6px;font-weight:500}
.hm th.rot{height:120px;vertical-align:bottom;text-align:left}.hm th.rot div{writing-mode:vertical-rl;transform:rotate(180deg);white-space:nowrap}
.grid td,.grid th{font-size:10px;padding:2px 3px;text-align:center;border:1px solid #fff;min-width:28px}.grid td.near40{outline:2px solid #111;outline-offset:-2px}.grid td.na{color:#bbb}
code{font-size:12px}.cbox{margin-top:12px;background:#fffbea;border:1px solid #f0e2a8;border-radius:6px;padding:8px}.cbox label{font-size:12px;color:#7a6400}
.cbox textarea{width:100%;min-height:60px;margin-top:4px;font:inherit}#cbar{position:fixed;bottom:12px;right:12px;background:#111;color:#fff;padding:8px 12px;border-radius:8px}
#cbar button{font:inherit}.hm.small td{width:20px;height:20px;padding:0}.hm.small th{font-size:10px}
.qnd{background:#eef6ff;border-left:4px solid #2f6fd6;padding:8px 12px;margin:12px 0;border-radius:4px}.qnd.warn{background:#fff4e5;border-color:#e08a00}
.scree .bar{position:relative;height:22px;margin:3px 0;background:#f3f3f3;max-width:600px}.scree .bar span{position:absolute;left:0;top:0;bottom:0;background:#7aa7e8}.scree .bar em{position:relative;padding-left:6px;font-size:12px;font-style:normal;line-height:22px}
.note{font-size:12px;color:#666}tr.hl td{background:#f5f9ff}"""
doc = f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Índices compuestos de wallets — Rentabilidad y Actividad</title><style>{css}</style></head><body>
<h1>Índices compuestos de wallets: Rentabilidad y Actividad</h1><p class="sub">Prototipo de análisis, sin conectar al bot · datos hasta el {B['data_end']} · generado el 14 nov 2026 · ampliado el 15 nov 2026 (métricas de copia y voto por mayoría)</p>
{''.join(sections)}{comment_js}</body></html>"""
open(out_path, 'w', encoding='utf-8').write(doc)
print(out_path, len(doc))
