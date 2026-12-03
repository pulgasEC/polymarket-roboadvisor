"""Simple-Spanish report sections for copy_metrics.py results (summary_copy.json). Used by build_html.py."""
import json, os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from ext_kpis import WI  # noqa: E402
import json, os

PATH = WI + '/summary_copy.json'
NAMES = dict(copy_edge='Edge al copiar a los 2 min', copy_ret='Retorno al copiar a los 2 min', copy_decay='Pérdida por copiar tarde (2 min)',
             decay_10m='Pérdida por copiar tarde (10 min)', keep_share='% del edge que conservamos', drift1h='Movimiento del precio 1 h después',
             drift24h='Movimiento del precio 24 h después', drift_res='Edge de la wallet (hasta resolución)', spec_gap='Ventaja de su mejor categoría',
             spec_hhi='Concentración en pocas categorías', conv_ic='Convicción: gana más en sus apuestas grandes', conv_gap='ROI apuestas grandes − pequeñas',
             roi_30d='ROI del último mes', pers_min30='Peor mes de los tres últimos', roi='ROI 90 d (referencia)', edge_price='Edge vs precio (referencia)',
             payoff='Payoff (referencia)')
WNAME = {None: 'sin ponderar', 'w_edge_price': 'ponderado por edge vs precio', 'w_payoff': 'ponderado por payoff', 'w_copy_edge': 'ponderado por edge al copiar'}


def load():
    return json.load(open(PATH)) if os.path.exists(PATH) else None


def wf_pool(rows, key):
    n = sum(r[key].get('n', 0) for r in rows)
    return n, (sum(r[key].get('roi', 0) * r[key].get('n', 0) for r in rows) / n if n else float('nan'))


def build(S, sec, pct, num):
    D, P = S['data'], S['pooled']
    cents = lambda x: '—' if x is None else f"{x*100:+.1f} ¢"
    C15, CA = S['consensus']['sel'], S['consensus']['all']
    base15, baseA = C15['results'][0], CA['results'][0]
    def find(C, k, win, conflict, weight):
        return next(r for r in C['results'] if r['k'] == k and r['window'] == win and r['conflict'] == conflict and r['weight'] == weight)
    k2 = find(C15, 2, 6 * 3600, True, None)
    k5 = find(CA, 5, 24 * 3600, False, 'w_copy_edge')
    wf15_c, wf15_b = wf_pool(C15['wf'], 'chosen'), wf_pool(C15['wf'], 'copy_all')
    wfA_c, wfA_b = wf_pool(CA['wf'], 'chosen'), wf_pool(CA['wf'], 'copy_all')
    T = {r['name']: r for r in S['wf_trade_copy']['table']}
    TW = {r['name']: r for r in S['wf_trade']['table']}
    PW = {r['name']: r for r in S['wf_pos']['table']}
    sp = S['spec_test']
    pers = S['persistence']
    rho = sum(p['rho_roi'] for p in pers) / len(pers)
    conv = S['conviction']

    sec('copia_resumen', 'Nuevas métricas y voto por mayoría: resumen', f"""
<div class="qnd"><b>En una frase:</b> copiar a una wallet 2 minutos tarde se come casi todo su edge; lo que mejor predice si nos conviene copiarla es <b>cómo nos fue copiándola antes</b>, y el voto por mayoría solo ayuda un poco dentro de las 15 wallets copiadas — no lo suficiente para cambiar el bot todavía.</div>
<ul>
<li><b>Copiar tarde cuesta mucho.</b> Las wallets compran, de media, {cents(P['whale_edge'])} por debajo de lo que «vale» la apuesta (edge por acción). Si entramos 2 minutos después pagamos {cents(P['slip']['120'])} más caro (1 ¢ de esto es el deslizamiento que suponemos), y nos queda solo {cents(P['copy_edge']['120'])}.</li>
<li><b>El mejor predictor nuevo:</b> el «retorno al copiar» de los últimos 90 días. Las 40 wallets con mejor retorno al copiar dieron {pct(T['copy_ret']['top_roi'])} al copiarlas el mes siguiente, frente a {pct(S['wf_trade_copy']['roi_all'])} copiando a todas (ganó en {T['copy_ret']['beats_all']} de {T['copy_ret']['folds']} fechas).</li>
<li><b>Sorpresa:</b> el «edge vs precio», que era la mejor métrica para predecir lo que gana <i>la wallet</i>, va al revés para predecir lo que ganamos <i>nosotros copiándola</i> (correlación {T['edge_price']['mean_ic']:+.2f}). Las wallets con más edge suelen ser rápidas y mueven el precio antes de que lleguemos.</li>
<li><b>Voto por mayoría en las 15 copiadas:</b> entrar solo cuando 2 de ellas compran lo mismo dio {pct(k2['roi'])} por apuesta ({int(k2['n'])} apuestas) frente a {pct(base15['roi'])} copiando todo ({int(base15['n'])} apuestas). Pero eligiendo la regla solo con el pasado, mes a mes, el resultado fue {pct(wf15_c[1])} frente a {pct(wf15_b[1])}: mejor, pero dentro del ruido.</li>
<li><b>Voto por mayoría en las ~100 wallets:</b> peor que copiar todo cuando bastan 2–3 wallets; con 5 o más parece bueno ({pct(k5['roi'])}), pero eligiendo la regla con el pasado salió {pct(wfA_c[1])} frente a {pct(wfA_b[1])}. No funciona de forma fiable.</li>
</ul>
<p><b>Recomendación:</b> no conectar nada al bot. Si queremos probar algo, en shadow: (1) añadir el «retorno al copiar» como métrica de selección o desempate, y (2) un modo «consenso de 2» dentro de las wallets copiadas que solo registre señales, para acumular más datos. Antes de nada, revisar <b>0x6485…a265</b>: es la wallet copiada que más opera y al copiarla 2 min tarde perdemos {cents(next((e['decay'] for e in S['examples'] if e['wallet'].startswith('0x6485')), None))} por acción, más que todo su edge.</p>
<p class="note">Datos: {D['trades']:,} operaciones de {D['wallets']} wallets entre el {D['first']} y el {D['last']} (Data API), precios minuto a minuto de CLOB y resolución de Gamma. {D['entries']:,} «entradas» (compras de una wallet en un mismo token sin pausas de más de 24 h); con precio de copia para {D['priced']:,}. Universo copiado: las {D['sel_wallets']} wallets de <code>whale_selection.json</code> ({D['sel_with_buys']} con compras en el período).</p>""")

    cat_rows = ''.join(f"<tr><td>{c['cat']}</td><td>{int(c['n']):,}</td><td>{cents(c['whale_edge'])}</td><td>{cents(c['copy_edge'])}</td></tr>"
                       for c in sorted(P['by_cat'], key=lambda c: -c['n']))
    ex = S['examples']
    sel_rows = ''.join(f"<tr><td>{e['wallet']}</td><td>{int(e['n'])}</td><td>{cents(e['edge_w'])}</td><td>{cents(e['decay'])}</td><td class='{'pos' if (e['copy_edge'] or 0) > 0 else 'neg'}'>{cents(e['copy_edge'])}</td></tr>"
                       for e in ex if e['sel'])
    sec('copiabilidad', 'Copiabilidad: ¿qué nos queda si copiamos tarde?', f"""
<div class="qnd"><b>En una frase:</b> de cada 3 ¢ de ventaja que tiene una wallet, al copiarla 2 minutos tarde nos queda medio céntimo.</div>
<p><b>Cómo lo medí.</b> Para cada compra de una wallet miré el precio real del mercado 30 segundos, 2 minutos y 10 minutos después, le sumé 1 ¢ de deslizamiento (lo que solemos pagar de más al cruzar el libro) y calculé qué habríamos ganado si la apuesta se resolvía a 1 o a 0.</p>
<p><b>Ejemplo.</b> Una wallet compra «Sí» a 0.50 y el mercado se resuelve en «Sí». Ella gana 0.50 por acción. Si a los 2 minutos el precio ya está en 0.52, nosotros compramos a 0.53 y ganamos 0.47: perdemos 3 ¢ por acción por llegar tarde. Si el mercado se resuelve en «No», perdemos 0.53 en vez de 0.50.</p>
<table class="t"><tr><th></th><th>Edge medio por acción</th><th>Retorno medio por $1</th></tr>
<tr><td>La wallet, a su precio</td><td>{cents(P['whale_edge'])}</td><td>{pct(P['whale_ret'])}</td></tr>
<tr><td>Nosotros, 30 s después</td><td>{cents(P['copy_edge']['30'])}</td><td>{pct(P['copy_ret']['30'])}</td></tr>
<tr class="hl"><td>Nosotros, 2 min después</td><td>{cents(P['copy_edge']['120'])}</td><td>{pct(P['copy_ret']['120'])}</td></tr>
<tr><td>Nosotros, 10 min después</td><td>{cents(P['copy_edge']['600'])}</td><td>{pct(P['copy_ret']['600'])}</td></tr></table>
<p class="note">«Edge por acción» = resultado (1 o 0) menos el precio pagado. El retorno por $1 se recorta a +1000% por apuesta para que un par de apuestas a 0.01 no dominen la media.</p>
<h3>Las wallets copiadas hoy (últimos 90 días hasta el 14 oct)</h3>
<table class="t"><tr><th>Wallet</th><th>Entradas con resultado</th><th>Su edge</th><th>Lo que perdemos por llegar 2 min tarde</th><th>Nuestro edge copiando</th></tr>{sel_rows}</table>
<div class="qnd"><b>Qué nos dice:</b> la mitad de las copiadas nos deja edge negativo o casi cero al copiarlas con 2 min de retraso. En general se copian mejor las que operan menos (por ejemplo 0xd0bf…9f9f, en política) y peor las muy activas, como 0x6485…a265, cuyo precio ya se ha movido cuando llegamos.</div>
<h3>Por categoría (todas las wallets)</h3>
<table class="t"><tr><th>Categoría</th><th>Entradas</th><th>Edge de la wallet</th><th>Nuestro edge a 2 min</th></tr>{cat_rows}</table>""")

    sec('timing', 'Timing: ¿el precio se mueve a su favor después de que compran?', f"""
<div class="qnd"><b>En una frase:</b> sí, el precio sube de media {cents(P['drift1h'])} en la primera hora tras su compra, y casi todo ese movimiento ocurre en los primeros minutos — justo lo que nos perdemos.</div>
<p><b>Ejemplo.</b> Si una wallet compra a 0.40 y una hora después el mercado está a 0.42, el «movimiento a 1 h» es +2 ¢. Que pase eso de forma sistemática indica que la wallet sabe algo antes que el mercado (o que su propia compra empuja el precio).</p>
<p>De media: +{P['drift1h']*100:.1f} ¢ a la hora y +{P['drift24h']*100:.1f} ¢ a las 24 h; el precio que nosotros pagamos a los 2 min ya está {P['slip']['120']*100 - 1:.1f} ¢ por encima del suyo (sin contar nuestro 1 ¢ de deslizamiento).</p>
<div class="qnd"><b>Qué nos dice:</b> como métrica para elegir wallets, el movimiento a 1 h casi no predice lo que gana la wallet después (correlación {TW['drift1h']['mean_ic']:+.2f}) y predice algo lo que ganamos copiando ({T['drift1h']['mean_ic']:+.2f}, positivo en {T['drift1h']['pos_folds']} de {T['drift1h']['folds']} fechas), pero sus 40 mejores no baten de forma clara a todas.</div>""")

    sec('especializacion', 'Especialización: ¿copiar solo su categoría fuerte?', f"""
<div class="qnd"><b>En una frase:</b> las wallets concentradas en pocas categorías se copian mejor, pero copiar solo «su mejor categoría» no ayuda: esa categoría fuerte del pasado no se repite.</div>
<p><b>Cómo lo medí.</b> Clasifiqué cada mercado (fútbol, tenis, eSports, cripto, política…) con las etiquetas de Polymarket. Para cada wallet miré en qué categoría tenía más edge en los 90 días anteriores (con al menos 8 entradas) y comparé, el mes siguiente, copiar todo frente a copiar solo esa categoría.</p>
<p><b>Ejemplo.</b> Si en agosto una wallet ganaba sobre todo en hockey, en septiembre copiaríamos solo sus apuestas de hockey.</p>
<table class="t"><tr><th></th><th>Retorno medio al copiar (mes siguiente)</th></tr>
<tr><td>Copiar todo lo de la wallet</td><td>{pct(sp['all_ret'])}</td></tr>
<tr><td>Copiar solo su categoría fuerte</td><td>{pct(sp['spec_ret'])}</td></tr></table>
<p class="note">{sp['n']} casos wallet-fecha; la categoría fuerte ganó en {sp['better']} de {sp['n']}.</p>
<div class="qnd"><b>Qué nos dice:</b> filtrar por categoría fuerte empeora. En cambio, la <b>concentración</b> (cuánto de su actividad está en pocas categorías) sí predijo bien lo que ganamos copiando: correlación {T['spec_hhi']['mean_ic']:+.2f}, positiva en {T['spec_hhi']['pos_folds']} de {T['spec_hhi']['folds']} fechas; sus 40 mejores dieron {pct(T['spec_hhi']['top_roi'])} frente a {pct(S['wf_trade_copy']['roi_all'])}. Las especialistas «de verdad» se copian mejor que las que apuestan a todo.</div>""")

    crow = ''.join(f"<tr><td>{a['bucket']}</td><td>{a['n']:,}</td><td>{pct(a['win'],0)}</td><td>{num(a['price'])}</td><td>{pct(a['roi'])}</td></tr>" for a in conv['positions'])
    crow2 = ''.join(f"<tr><td>{a['bucket']}</td><td>{a['n']:,}</td><td>{cents(a['whale_edge'])}</td><td>{cents(a['copy_edge'])}</td></tr>" for a in conv['copies'])
    sec('conviccion', 'Convicción: ¿las apuestas grandes de una wallet son mejores?', f"""
<div class="qnd"><b>En una frase:</b> en las operaciones recientes, cuando una wallet apuesta más de lo normal, copiarla sale mejor; en su historial largo no está tan claro.</div>
<p><b>Cómo lo medí.</b> Comparo cada apuesta con la mediana de las 200 apuestas anteriores de la misma wallet (sin mirar el futuro). «2–5×» quiere decir que apostó entre 2 y 5 veces lo que suele.</p>
<p><b>Ejemplo.</b> Una wallet que suele apostar $100 y de repente pone $400 está en el grupo «2–5×».</p>
<h3>Operaciones de los últimos 4 meses (precio de copia a 2 min)</h3>
<table class="t"><tr><th>Tamaño vs su mediana</th><th>Entradas</th><th>Edge de la wallet</th><th>Nuestro edge copiando</th></tr>{crow2}</table>
<h3>Historial completo de posiciones (lo que ganó la wallet)</h3>
<table class="t"><tr><th>Tamaño vs su mediana</th><th>Apuestas</th><th>Acierto</th><th>Precio medio</th><th>ROI</th></tr>{crow}</table>
<div class="qnd"><b>Qué nos dice:</b> en los últimos meses, las apuestas grandes (1× o más) tienen bastante más edge que las pequeñas, y lo conservan al copiarlas; las pequeñas (menos de la mitad de lo normal) nos dejan edge negativo. En el historial largo las grandes aciertan más pero compran más caro, así que su ROI es algo menor. Como métrica para <i>elegir wallets</i> no sirve (correlación {PW['conv_ic']['mean_ic']:+.2f}). Como <i>filtro de operaciones</i> (no copiar las compras muy pequeñas) merece una prueba en shadow.</div>""")

    sec('persistencia', 'Persistencia: ¿quien gana un mes gana el siguiente?', f"""
<div class="qnd"><b>En una frase:</b> las wallets mantienen su «estilo» de un mes a otro, pero eso apenas sirve para elegir las mejores del mes siguiente.</div>
<p><b>Cómo lo medí.</b> Partí el historial en bloques de 30 días y comparé el orden de las wallets (por ROI) en un bloque con el del siguiente.</p>
<p><b>Ejemplo.</b> Si la wallet que fue 1ª en septiembre queda 3ª en octubre y la última sigue última, la correlación es alta.</p>
<p>Correlación media entre meses consecutivos: <b>{rho:+.2f}</b> ({len(pers)} pares de meses). El 20% mejor de un mes acabó con ROI positivo el mes siguiente casi siempre.</p>
<div class="qnd warn"><b>Ojo:</b> parece mucha persistencia, pero está inflada porque todas estas wallets son «supervivientes» (están aquí porque hoy van bien) y porque parte es estilo (quien compra favoritos a 0.95 siempre tiene ROI pequeño y estable). Por eso, como predictor walk-forward, el ROI del último mes da solo {PW['roi_30d']['mean_ic']:+.2f} y el «peor mes» {PW['pers_min30']['mean_ic']:+.2f}, muy por debajo del edge vs precio ({PW['edge_price']['mean_ic']:+.2f}).</div>""")

    def rows(tab, roi_all):
        out = []
        for r in tab:
            cls = 'pos' if r['mean_ic'] > 0.05 else ('neg' if r['mean_ic'] < -0.05 else '')
            out.append(f"<tr><td>{NAMES.get(r['name'], r['name'])}</td><td class='{cls}'>{r['mean_ic']:+.2f}</td><td>{r['pos_folds']} de {r['folds']}</td><td>{pct(r['top_roi'])}</td><td>{r['beats_all']} de {r['folds']}</td></tr>")
        return ''.join(out)
    head = '<table class="t"><tr><th>Métrica</th><th>Correlación media</th><th>Fechas positivas</th><th>Resultado de sus 40 mejores</th><th>40 mejores baten a todas</th></tr>'
    sec('copia_wf', 'Todas las métricas nuevas, probadas sin mirar el futuro', f"""
<div class="qnd"><b>En una frase:</b> para predecir lo que ganamos <i>copiando</i>, las mejores son el retorno al copiar y la concentración; para predecir lo que gana <i>la wallet</i>, siguen ganando edge vs precio y payoff.</div>
<p>En cada fecha calculé la métrica solo con los 90 días anteriores y miré qué pasó en los 30 días siguientes. «Correlación» = si el orden por la métrica se parece al orden por resultado (0 = nada, 1 = perfecto; 0.15–0.20 ya es útil en esto).</p>
<h3>A. Lo que ganamos copiando el mes siguiente (todas: {pct(S['wf_trade_copy']['roi_all'])})</h3>
{head}{rows(S['wf_trade_copy']['table'], S['wf_trade_copy']['roi_all'])}</table>
<h3>B. Lo que gana la wallet el mes siguiente (todas: {pct(S['wf_trade']['roi_all'])})</h3>
{head}{rows(S['wf_trade']['table'], S['wf_trade']['roi_all'])}</table>
<p class="note">A y B: {S['wf_trade']['folds']} fechas ({', '.join(S['wf_trade']['cutoffs'])}), porque solo hay operaciones desde mediados de julio; las dos últimas casi coinciden. Entre {min(S['wf_trade_copy']['n_per_fold'])} y {max(S['wf_trade_copy']['n_per_fold'])} wallets por fecha, así que «40 mejores» es poco selectivo.</p>
<h3>C. Convicción y persistencia con el historial largo (todas: {pct(S['wf_pos']['roi_all'])})</h3>
{head}{rows(S['wf_pos']['table'], S['wf_pos']['roi_all'])}</table>
<p class="note">C: {S['wf_pos']['folds']} fechas (mayo–octubre).</p>""")

    def crow_(r, label):
        return (f"<tr><td>{label}</td><td>{int(r['n']):,}</td><td class='{'pos' if r['roi'] > 0 else 'neg'}'>{pct(r['roi'])}</td><td>{r['pnl']:+,.0f}</td>"
                f"<td>{pct(r['hit'],0)}</td><td>{r['dd']:,.0f}</td><td>±{pct(r['se'])}</td></tr>")
    def ctable(C, picks):
        h = '<table class="t"><tr><th>Regla</th><th>Apuestas</th><th>ROI por apuesta</th><th>P&L con $1 por apuesta</th><th>Acierto</th><th>Peor caída ($)</th><th>Error típico del ROI</th></tr>'
        h += crow_(C['results'][0], '<b>Copiar todo</b> (la primera compra de cada token)')
        for (k, win, conf, w) in picks:
            r = find(C, k, win, conf, w)
            if r.get('n', 0) >= 1:
                h += crow_(r, f"{k} wallets en {win // 3600} h{', sin conflicto' if conf else ''}, {WNAME[w]}")
        return h + '</table>'
    def wfrows(C):
        return ''.join(f"<tr><td>{w['month']}</td><td>{w['cfg']['k']} en {w['cfg']['window'] // 3600} h{', sin conflicto' if w['cfg']['conflict'] else ''}, {WNAME[w['cfg']['weight']]}</td>"
                       f"<td>{int(w['chosen'].get('n', 0))} · {pct(w['chosen'].get('roi'))}</td><td>{int(w['copy_all'].get('n', 0))} · {pct(w['copy_all'].get('roi'))}</td></tr>" for w in C['wf'])
    picks15 = [(2, 3600, False, None), (2, 6 * 3600, False, None), (2, 6 * 3600, True, None), (2, 24 * 3600, True, None), (2, 6 * 3600, True, 'w_copy_edge'), (3, 24 * 3600, True, 'w_copy_edge')]
    picksA = [(2, 6 * 3600, False, None), (3, 6 * 3600, False, None), (4, 24 * 3600, False, None), (5, 24 * 3600, False, None), (5, 24 * 3600, False, 'w_copy_edge'), (5, 24 * 3600, True, 'w_copy_edge')]
    sec('mayoria', 'Voto por mayoría: entrar solo si varias wallets coinciden', f"""
<div class="qnd"><b>En una frase:</b> dentro de las 15 copiadas, esperar a que 2 coincidan mejora el resultado por apuesta, pero hace unas 25 veces menos apuestas y la mejora no es estadísticamente segura; con las ~100 wallets no funciona.</div>
<p><b>La regla.</b> No copiamos cada compra: esperamos a que al menos <i>k</i> wallets distintas compren el mismo resultado dentro de una ventana (1 h, 6 h o 24 h). Entramos 2 minutos después de la compra que completa la mayoría, pagando el precio de ese momento + 1 ¢, una sola vez por token, con $1 por apuesta. «Sin conflicto» = no entramos si alguna wallet compró el resultado contrario en esa ventana. «Ponderado» = cada wallet vota con un peso de 0 a 2 según su puntuación en la fecha anterior (edge vs precio, payoff o edge al copiar), y hace falta que los pesos sumen <i>k</i>. Se respeta el límite del bot de no comprar a 0.99 o más.</p>
<p><b>Ejemplo.</b> A las 20:00 la wallet A compra «Real Madrid gana» a 0.55; a las 21:10 la wallet B compra lo mismo. Con k = 2 y ventana de 6 h, entramos a las 21:12 al precio de ese momento + 1 ¢. Con ventana de 1 h no entramos (pasaron 70 minutos).</p>
<h3>Con las {C15['wallets']} wallets copiadas (agosto – 15 nov)</h3>
{ctable(C15, picks15)}
<p class="note">Con k = 3 sin ponderar solo hubo 1 apuesta: las copiadas casi nunca coinciden tres a la vez.</p>
<h3>Con las {CA['wallets']} wallets de la base</h3>
{ctable(CA, picksA)}
<h3>La prueba honesta: elegir la regla con los meses anteriores</h3>
<p>Cada mes uso la regla (k, ventana, conflicto, peso) que mejor funcionó en los meses anteriores y la comparo con copiar todo ese mes.</p>
<table class="t"><tr><th>Mes</th><th>Regla elegida (15 copiadas)</th><th>Resultado: apuestas · ROI</th><th>Copiar todo: apuestas · ROI</th></tr>{wfrows(C15)}
<tr class="tot"><td>Total</td><td></td><td>{int(wf15_c[0])} · {pct(wf15_c[1])}</td><td>{int(wf15_b[0])} · {pct(wf15_b[1])}</td></tr></table>
<table class="t"><tr><th>Mes</th><th>Regla elegida (~100 wallets)</th><th>Resultado: apuestas · ROI</th><th>Copiar todo: apuestas · ROI</th></tr>{wfrows(CA)}
<tr class="tot"><td>Total</td><td></td><td>{int(wfA_c[0])} · {pct(wfA_c[1])}</td><td>{int(wfA_b[0])} · {pct(wfA_b[1])}</td></tr></table>
<div class="qnd"><b>Qué nos dice:</b>
<ul><li>En las 15 copiadas, el consenso de 2 gana a copiar todo en todas sus variantes ({pct(k2['roi'])} frente a {pct(base15['roi'])}), con caídas mucho menores ({k2['dd']:,.0f} $ frente a {base15['dd']:,.0f} $ con $1 por apuesta). Saltarse los conflictos ayuda un poco. Pero con ~300 apuestas el error típico es ±{pct(k2['se'])}: la diferencia es de 1 a 1.5 errores típicos, sugerente pero no concluyente. En noviembre (mes incompleto) salió al revés.</li>
<li>Las señales de consenso aguantan mejor el retraso: copiando a los 10 minutos el consenso de 2 da {pct(k2['delay']['600'].get('roi'))}, mientras que copiar todo baja a {pct(base15['delay']['600'].get('roi'))}. Copiar todo a su precio exacto daría {pct(base15['delay']['0'].get('roi'))}: casi toda la ventaja se pierde en los 2 primeros minutos.</li>
<li>En las ~100 wallets, cuando 2 o 3 coinciden suele ser en cripto y tenis (con k = 2 y 6 h, cripto es el 26% de las señales y pierde un 30% por apuesta) y sale <i>peor</i> que copiar todo. Con 5 o más mejora, pero elegir la regla con el pasado no funcionó: cada mes «ganaba» una regla distinta.</li></ul></div>""")

    sec('copia_limites', 'Límites de este estudio', f"""
<div class="qnd"><b>En una frase:</b> son 4 meses de datos de wallets que hoy van bien, así que los números sirven para comparar reglas entre sí, no para prometer rentabilidad.</div>
<ul>
<li><b>Sesgo de supervivencia:</b> las wallets están en la base porque hoy pasan los filtros; sus resultados pasados están inflados.</li>
<li><b>Poco tiempo:</b> operaciones desde el {D['first']}; 5 fechas (solapadas) para las métricas de copia y 3 meses de prueba honesta para el consenso. {len(D['truncated'])} wallets muy activas solo tienen sus últimas 12.000 operaciones (algunas, solo desde noviembre).</li>
<li><b>Precio de copia aproximado:</b> uso el primer precio por minuto tras el retraso + 1 ¢; no simulo la profundidad del libro ni comisiones. Para las wallets no copiadas usé una muestra de sus operaciones (corregida con pesos).</li>
<li><b>Solo mercados ya resueltos:</b> las apuestas de noviembre en mercados abiertos no cuentan, y los mercados cortos pesan más.</li>
<li>Nada de esto está conectado al bot; no se reinició ningún servicio.</li>
</ul>""")
