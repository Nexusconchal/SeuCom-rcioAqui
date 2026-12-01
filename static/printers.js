// Quadro "Impressoras" em Imprimir notinha: lista as impressoras que o agente achou no computador da loja e,
// para cada uma, o lojista dá um nome, liga ou desliga, escolhe o que ela imprime (via do caixa, comanda de
// preparo de todas ou só algumas categorias do cardápio, via do entregador) e para quais pedidos (entrega,
// retirada), e manda um teste. Embaixo, um pedido de exemplo mostra como o pedido vai sair dividido (a conta é
// feita no servidor, a mesma usada para imprimir) e dá para imprimir esse pedido de teste de verdade.
import { $, esc, api, toast, icon } from './ui.js';

const MODES = ['entrega', 'retirada'];
const key = s => String(s || '').trim().toLocaleLowerCase('pt-BR');
const post = (url, body) => api(url, {method: 'POST', body: JSON.stringify(body)});

export function printersSection(){
  return '<section class="panel print-printers" id="print-printers"><div class="section-heading"><div><span class="eyebrow">VÁRIAS IMPRESSORAS</span><h2>Impressoras</h2><p class="muted">Use quantas quiser (até 30): uma só para lanche, outra para pizza, outra para a via do entregador, outra só para retirada. O pedido sai dividido: cada impressora recebe só a parte dela. Funciona com o agente de impressão acima.</p></div><span class="feature-icon">'+icon('print')+'</span></div><div id="pr-root"><p class="muted">Carregando…</p></div></section>';
}

export async function bindPrinters(){
  const root = $('#pr-root'); if(!root) return;
  let st = null, draft = [], revision = 0, simMode = 'entrega', dirty = false, timer = 0, asked = 0;
  const found = () => st?.agent?.printers || [];
  const v2 = () => String(st?.agent?.version || '') >= '2';
  const paperOf = f => f.paper === 58 || /(^|[^0-9])58([^0-9]|$)/.test(f.name + ' ' + (f.driver || '')) ? 58 : 80;
  const fresh = (f, on = false) => ({id: 'p' + Math.random().toString(36).slice(2, 9), name: f.name, label: '', on, paper: paperOf(f), caixa: false, cozinha: false, entregador: false, sections: [], modes: [...MODES]});
  // Primeira vez: a impressora principal (e a da cozinha, se o agente tiver) já vem como funciona hoje.
  function merge(){
    const saved = st.setup?.printers || [], list = saved.map(p => ({...p, sections: [...p.sections], modes: [...p.modes], _some: p.sections.length > 0}));
    for(const f of found()){
      if(list.some(p => p.name === f.name)) continue;
      const p = fresh(f);
      if(!saved.length && f.name === st.agent.counter){p.on = true; p.label = 'Caixa'; p.caixa = true; p.cozinha = !st.agent.kitchen && st.agent.kitchen_copy !== false;}
      if(!saved.length && f.name === st.agent.kitchen && st.agent.kitchen_copy !== false){p.on = true; p.label = 'Cozinha'; p.cozinha = true;}
      list.push(p);
    }
    return list.slice(0, st.max || 30);
  }
  const clean = () => draft.map(({_some, ...p}) => ({...p, label: p.label || p.name}));
  const when = iso => new Date(iso).toLocaleString('pt-BR', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
  function status(){
    const a = st.agent;
    if(!a.installed) return '<p class="pr-status off">O agente de impressão ainda não está instalado. Baixe o agente no quadro acima e abra no computador da loja. Depois as impressoras aparecem aqui.</p>';
    if(!v2()) return '<p class="pr-status off">⚠️ O agente de impressão deste computador é da versão antiga. Para usar várias impressoras, clique em <b>Baixar agente de impressão</b> no quadro acima e abra o arquivo no computador da loja.</p>';
    const n = found().length, scan = '<button type="button" class="btn secondary small" data-pr-scan '+(st.scanning ? 'disabled' : '')+'>'+(st.scanning ? 'Procurando…' : '🔄 Procurar de novo')+'</button>';
    if(a.active) return '<div class="pr-status on"><span>✅ Computador da loja ligado. '+(n ? 'Encontrou '+n+' impressora'+(n === 1 ? '' : 's')+'.' : 'Não encontrou impressoras.')+'</span>'+scan+'</div>';
    return '<div class="pr-status off"><span>⚠️ '+(a.last_seen ? 'O computador da loja não responde desde '+when(a.last_seen)+'. Ligue o computador.' : 'Abra o instalador no computador da impressora.')+'</span>'+scan+'</div>';
  }
  function card(p, i){
    const all = st.sections || [], f = found().find(x => x.name === p.name), missing = found().length > 0 && !f, some = p._some || p.sections.length > 0, keys = new Set(p.sections.map(key));
    const chips = [...all, ...p.sections.filter(s => !all.some(a => key(a) === key(s)))].map(s => '<label class="pr-chip"><input type="checkbox" data-pr-section="'+esc(s)+'" '+(keys.has(key(s)) ? 'checked' : '')+'> '+esc(s)+(all.some(a => key(a) === key(s)) ? '' : ' <small>(não existe mais)</small>')+'</label>').join('');
    const box = (k, title, hint) => '<label class="pr-choice"><span><b>'+title+'</b><small>'+hint+'</small></span><input type="checkbox" data-pr="'+k+'" '+(p[k] ? 'checked' : '')+'></label>';
    return '<article class="pr-card '+(p.on ? '' : 'off')+'" data-pr-card="'+i+'">'+
      '<div class="pr-head"><label class="pr-on"><input type="checkbox" data-pr="on" '+(p.on ? 'checked' : '')+'><span>'+(p.on ? 'Ligada' : 'Desligada')+'</span></label>'+
      '<div class="pr-title"><b>'+esc(p.label || p.name)+'</b><small>'+esc(p.name)+(f?.thermal ? ' • impressora de notinha' : '')+(missing ? ' • ⚠️ não encontrada no computador agora' : '')+'</small></div></div>'+
      '<div class="pr-body" '+(p.on ? '' : 'hidden')+'>'+
      '<label class="pr-field">Nome desta impressora<input data-pr="label" maxlength="40" value="'+esc(p.label === p.name ? '' : p.label)+'" placeholder="Ex.: Caixa, Lanches, Pizza, Entregador"></label>'+
      '<fieldset class="pr-what"><legend>O que ela imprime</legend>'+
      box('caixa', 'Via completa do caixa', 'O pedido inteiro, com valores e forma de pagamento.')+
      box('cozinha', 'Comanda de preparo', 'Só os itens, em letra grande, para quem prepara.')+
      '<div class="pr-sections" '+(p.cozinha ? '' : 'hidden')+'>'+
      '<label class="pr-radio"><input type="radio" name="pr-all-'+i+'" data-pr="all" value="1" '+(some ? '' : 'checked')+'> Todos os itens do pedido</label>'+
      '<label class="pr-radio"><input type="radio" name="pr-all-'+i+'" data-pr="all" value="0" '+(some ? 'checked' : '')+'> Só os itens destas categorias do cardápio:</label>'+
      '<div class="pr-chips" '+(some ? '' : 'hidden')+'>'+(chips || '<small class="muted">Seu cardápio ainda não tem categorias.</small>')+'</div></div>'+
      box('entregador', 'Via do entregador', 'Endereço em letra grande e quanto cobrar. Só nos pedidos de entrega.')+
      '</fieldset>'+
      '<fieldset class="pr-modes"><legend>Quais pedidos</legend>'+MODES.map(m => '<label class="pr-chip"><input type="checkbox" data-pr-mode="'+m+'" '+(p.modes.includes(m) ? 'checked' : '')+'> '+(m === 'entrega' ? 'Entrega' : 'Retirada e balcão')+'</label>').join('')+'</fieldset>'+
      '<div class="pr-foot"><label>Papel <select data-pr="paper"><option value="80" '+(p.paper !== 58 ? 'selected' : '')+'>80 mm</option><option value="58" '+(p.paper === 58 ? 'selected' : '')+'>58 mm</option></select></label>'+
      '<button type="button" class="btn secondary small" data-pr-test>'+icon('print')+' Testar esta impressora</button>'+(missing ? '<button type="button" class="btn secondary small danger" data-pr-remove>Tirar da lista</button>' : '')+'</div>'+
      '</div></article>';
  }
  const pending = () => draft.filter(p => p.on && p.cozinha && p._some && !p.sections.length).map(p => '"'+(p.label || p.name)+'": marque pelo menos uma categoria, ou escolha Todos os itens.');
  // Prévia: o servidor divide um pedido de exemplo com a lista que está na tela (mesmo antes de salvar).
  function preview(){
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const ask = ++asked, warn = $('#pr-warn'), plan = $('#pr-plan'); if(!warn) return;
      if(!draft.length){warn.innerHTML = ''; return;}
      try{
        const r = await post('/api/admin/print-setup/preview', {printers: clean(), mode: simMode}); if(ask !== asked) return;
        warn.innerHTML = [...pending(), ...r.warnings].map(w => '<p>⚠️ '+esc(w)+'</p>').join('');
        const by = new Map();
        for(const x of r.plan){if(!by.has(x.name)) by.set(x.name, {label: x.printer, lines: []}); by.get(x.name).lines.push(x.via === 'caixa' ? 'Via completa do caixa' : x.via === 'entregador' ? 'Via do entregador' : (x.others ? 'Comanda OUTROS ITENS: ' : 'Comanda: ')+x.items.join(', '));}
        plan.innerHTML = '<p class="pr-order">Pedido de exemplo: '+esc(r.order.join(', '))+'</p>'+(by.size ? '<ol class="pr-plan">'+[...by.values()].map(x => '<li><b>🖨️ '+esc(x.label)+'</b>'+x.lines.map(l => '<span>'+esc(l)+'</span>').join('')+'</li>').join('')+'</ol>' : '<p class="pr-empty">Com essa escolha, nenhuma impressora imprime este pedido.</p>');
      }catch(error){if(ask === asked){warn.innerHTML = [...pending().map(w => '<p>⚠️ '+esc(w)+'</p>'), '<p>⚠️ '+esc(error.message)+'</p>'].join('');plan.innerHTML = '';}}
    }, 300);
    const save = root.querySelector('[data-pr-save]'); if(save) save.textContent = dirty ? 'Salvar impressoras' : '✅ Tudo salvo';
  }
  function paint(){
    root.innerHTML = status()+
      (draft.length ? '<p class="pr-hint">Ligue as impressoras que vai usar e escolha o que cada uma imprime. Um pedido com lanche e pizza, por exemplo, sai com a comanda do lanche numa e a da pizza na outra.</p><div class="pr-list">'+draft.map(card).join('')+'</div>' : '<p class="muted">Nenhuma impressora ainda. Quando o agente de impressão estiver ligado no computador da loja, elas aparecem aqui.</p>')+
      '<div id="pr-warn" class="pr-warn"></div>'+
      (draft.length ? '<section class="pr-sim"><h3>Como um pedido vai sair</h3><div class="pr-sim-modes">'+MODES.map(m => '<button type="button" class="pr-chip '+(simMode === m ? 'active' : '')+'" data-pr-sim="'+m+'">'+(m === 'entrega' ? 'Entrega' : 'Retirada')+'</button>').join('')+'</div><div id="pr-plan"></div></section>' : '<div id="pr-plan" hidden></div>')+
      '<div class="pr-actions"><button type="button" class="btn" data-pr-save '+(draft.length ? '' : 'disabled')+'>Salvar impressoras</button><button type="button" class="btn secondary" data-pr-sample '+(draft.length && st.agent.installed ? '' : 'disabled')+'>'+icon('print')+' Imprimir pedido de teste dividido</button></div>';
    preview();
  }
  async function load(){st = await api('/api/admin/print-setup'); revision = st.setup?.revision || 0;}
  try{await load(); draft = merge(); dirty = !(st.setup?.printers || []).length && draft.length > 0; paint();}
  catch(error){
    // Caixa e Cozinha não mudam as impressoras: o quadro some para eles.
    if(error.status === 403){$('#print-printers')?.remove(); return;}
    root.innerHTML = '<p class="pr-status off">'+esc(error.message)+'</p>'; return;
  }
  const at = el => {const c = el.closest('[data-pr-card]'); return c ? draft[Number(c.dataset.prCard)] : null;};
  root.addEventListener('input', e => {if(!e.target.matches('[data-pr="label"]')) return; const p = at(e.target); if(!p) return; p.label = e.target.value.trim(); dirty = true;
    e.target.closest('.pr-card').querySelector('.pr-title b').textContent = p.label || p.name; preview();});
  root.addEventListener('change', e => {const p = at(e.target); if(!p) return; const t = e.target, k = t.dataset.pr; dirty = true;
    if(['on', 'caixa', 'cozinha', 'entregador'].includes(k)) p[k] = t.checked;
    if(k === 'paper') p.paper = Number(t.value) === 58 ? 58 : 80;
    if(k === 'all'){p._some = t.value === '0'; if(!p._some) p.sections = [];}
    if(t.dataset.prSection !== undefined){const s = t.dataset.prSection; p.sections = t.checked ? [...p.sections.filter(x => key(x) !== key(s)), s] : p.sections.filter(x => key(x) !== key(s)); p._some = true;}
    if(t.dataset.prMode) p.modes = MODES.filter(m => m === t.dataset.prMode ? t.checked : p.modes.includes(m));
    if(['on', 'cozinha', 'all'].includes(k)) t.closest('.pr-card').outerHTML = card(p, draft.indexOf(p));
    preview();});
  root.addEventListener('click', async e => {const b = e.target.closest('button'); if(!b) return;
    try{
      if(b.dataset.prSim){simMode = b.dataset.prSim; root.querySelectorAll('[data-pr-sim]').forEach(x => x.classList.toggle('active', x === b)); preview(); return;}
      if(b.matches('[data-pr-remove]')){const p = at(b); draft = draft.filter(x => x !== p); dirty = true; paint(); return;}
      if(b.matches('[data-pr-scan]')){b.disabled = true; b.textContent = 'Procurando…'; await post('/api/admin/print-setup/scan', {}); toast('Pedido enviado ao computador da loja. Em alguns segundos a lista atualiza.');
        for(let n = 0; n < 10; n++){await new Promise(r => setTimeout(r, 3000)); if(!root.isConnected) return; await load(); if(!st.scanning) break;}
        for(const f of found()) if(!draft.some(p => p.name === f.name) && draft.length < (st.max || 30)){draft.push(fresh(f)); dirty = true;}
        paint(); return;}
      const bad = draft.find(p => p.on && p.cozinha && p._some && !p.sections.length);
      if((b.matches('[data-pr-save]') || b.matches('[data-pr-sample]')) && bad) throw new Error('Na impressora "'+(bad.label || bad.name)+'", marque pelo menos uma categoria ou escolha Todos os itens.');
      if(b.matches('[data-pr-test]')){const p = at(b); b.disabled = true; const r = await post('/api/admin/print-setup/test', {printer: p.name, printers: clean()});
        toast(!r.updated ? 'Teste enviado, mas o agente é da versão antiga: baixe o agente de novo para ele sair.' : r.active ? 'Teste enviado para "'+(p.label || p.name)+'". Sai em alguns segundos.' : 'O computador da loja está desligado: o teste sai quando ele ligar.'); b.disabled = false; return;}
      if(b.matches('[data-pr-sample]')){b.disabled = true; const r = await post('/api/admin/print-setup/test', {printers: clean(), mode: simMode}); const n = new Set(r.tickets.map(t => t.printer)).size;
        toast(!r.updated ? 'Pedido de teste enviado, mas o agente é da versão antiga: baixe o agente de novo.' : r.active ? 'Pedido de teste enviado: sai dividido em '+n+' impressora'+(n === 1 ? '' : 's')+' ('+r.tickets.length+' notinha'+(r.tickets.length === 1 ? '' : 's')+').' : 'O computador da loja está desligado: o pedido de teste sai quando ele ligar.'); b.disabled = false; return;}
      if(b.matches('[data-pr-save]')){b.disabled = true; const r = await post('/api/admin/print-setup', {printers: clean(), revision}); revision = r.revision; st.setup = {printers: r.printers, revision: r.revision};
        draft = merge(); dirty = false; paint(); toast(v2() || !st.agent.installed ? 'Impressoras salvas. Os próximos pedidos já saem assim.' : 'Impressoras salvas. Elas passam a valer quando o agente for atualizado (baixe o agente de novo).'); return;}
    }catch(error){toast(error.message); b.disabled = false; if(b.matches('[data-pr-save]')) b.textContent = 'Salvar impressoras';}
  });
}
