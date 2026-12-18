// Replace icons before Alpine clones its templates.
function icons(root) {
  if (!window.lucide) return
  for (const el of root.querySelectorAll('[data-lucide]')) {
    const name = el.dataset.lucide.replace(/(^|-)([a-z])/g, (_,dash,c)=>c.toUpperCase())
    const src = lucide.icons[name]
    if (src) el.replaceWith(lucide.createElement(src, {'aria-hidden':'true'}))
  }
  root.querySelectorAll('template').forEach(t=>icons(t.content))
}
icons(document)

async function api(path, method='GET', body) {
  const response = await fetch('/api/'+path, {
    method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
  })
  if(response.status===204) return
  const result = await response.json().catch(()=>null)
  if (!response.ok || !result) {
    const message=typeof result?.detail==='string'?result.detail:'Не удалось получить данные сервера'
    throw Object.assign(Error(message),{status:response.status})
  }
  return result
}

const num = new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2})
const decimal = new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2})
const rub = n => n==null ? '' : n/100
const minor = n => n==='' || n==null ? null : Math.round(Number(n)*100)
const money = (n,sign=false) => n==null ? '—' : (sign && n>0?'+':'')+(n%100?decimal:num).format(n/100)+' ₽'
const tone = n => n>0?'positive':n<0?'negative':''
const time = (d,full=false) => !d?'—':new Date(d).toLocaleString('ru-RU',{
  ...(full?{day:'2-digit',month:'2-digit',second:'2-digit'}:{}),hour:'2-digit',minute:'2-digit'
})
const periods = [['today','Сегодня'],['7d','7 дней'],['30d','30 дней'],['all','Всё время']]
const statuses = {paid:['Оплачен','info'],closed:['Закрыт','positive'],completed:['Выполнен','positive'],
  refunded:['Возврат','negative'],cancelled:['Отменён','negative'],canceled:['Отменён','negative'],
  pending:['В ожидании','amber'],dispute:['Спор','amber'],unknown:['Неизвестно','']}

// Keep calendar gaps visible instead of drawing two distant sales on adjacent days.
function chartDays(rows){
  if(rows.length<2)return rows
  const days=[]
  for(const row of rows){
    if(days.length){
      const until=Date.parse(row.date)
      for(let t=Date.parse(days.at(-1).date)+86400000;t<until;t+=86400000){
        days.push({date:new Date(t).toISOString().slice(0,10),revenue:0,net_profit:0,orders_count:0})
      }
    }
    days.push(row)
  }
  return days
}

function makeChart(canvas,days,metric) {
  const ctx=canvas.getContext('2d')
  const mono={family:'JetBrains Mono, monospace',size:11}
  const grid={color:'rgba(255,255,255,0.05)',drawTicks:false}
  const ticks={font:mono,color:'#9297a6',padding:10,maxRotation:0,maxTicksLimit:7}
  return new Chart(ctx,{
    type:'line',
    data:{labels:days.map(d=>d.date.split('-').reverse().join('.')),datasets:[{
      data:days.map(d=>metric==='orders_count'?d[metric]:d[metric]/100),fill:true,tension:0.35,borderColor:'#10B981',borderWidth:2.5,
      pointRadius:days.length===1?5:0,pointHoverRadius:5,pointBackgroundColor:'#10b981',pointHoverBorderColor:'#cefcee',
      backgroundColor({chart}){
        if(!chart.chartArea) return 'transparent'
        const g=ctx.createLinearGradient(0,chart.chartArea.top,0,chart.chartArea.bottom)
        g.addColorStop(0,'rgba(16,185,129,.32)');g.addColorStop(1,'rgba(16,185,129,0)')
        return g
      }
    }]},
    options:{animation:false,responsive:true,maintainAspectRatio:false,interaction:{intersect:false,mode:'index'},
      plugins:{legend:{display:false},tooltip:{backgroundColor:'#181b22',borderColor:'#353843',borderWidth:1,
        padding:12,cornerRadius:8,displayColors:false,titleFont:mono,bodyFont:{...mono,size:14},
        bodyColor:'#52dbaf',callbacks:{label:i=>num.format(i.parsed.y)+(metric==='orders_count'?' шт.':' ₽')}}},
      scales:{x:{grid,border:{display:false},offset:days.length===1,ticks:{...ticks,callback(i){
        return this.getLabelForValue(i).slice(0,5)
      }}},y:{grid,border:{display:false},beginAtZero:true,ticks:{...ticks,maxTicksLimit:6,callback:n=>num.format(n)}}}}
  })
}

document.addEventListener('alpine:init',()=>Alpine.data('pilot',()=>{
  let timer,chart,seq=0,toastId=0,focusBack,chartKey
  // Never bind pasted credentials to Alpine or an HTML value.
  const credentials={key:'',proxy:''}
  return {
    ...automation(),
    ...ownerTools(),
    titles:['Аналитика','Лоты и репрайсер','Чат и ИИ-автопилот','Живой лог','Аккаунт и защита'],
    tab:0,mobile:false,panel:'',loading:true,busy:'',fault:'',updated:'',toasts:[],
    state:{dry_run:true},account:{},logs:{items:[],unread_count:0},frozen:false,level:'Все',cutoff:0,
    stats:{},orders:[],periods,period:'7d',query:'',filter:0,lots:[],costs:{},editor:{},
    chats:[],messages:[],rules:[],buyer:'',thread:null,draft:'',isRules:false,
    ua:'',hasKey:false,hasProxy:false, money,rub,tone,time,
    init(){
      this.setupAutomation()
      this.refresh()
      timer=setInterval(()=>{if((!document.hidden||this.sound)&&!this.busy) this.refresh(true)},15000)
    },
    destroy(){this.stopAutomation();clearInterval(timer);chart?.destroy();this.forget()},
    get orderCards(){return this.orderInfo?.orders||[]},
    get orderCard(){
      const id=this.choice?Number(this.choice):this.orderInfo?.selected_id
      return this.orderCards.find(o=>o.id===id)
    },
    get orderConflict(){
      return !!this.choice&&this.orderInfo?.reason==='number'&&this.orderInfo.selected_id!==Number(this.choice)
    },
    get topic(){
      return {delivery:'Где товар',status:'Оплата и статус',instructions:'Как активировать',
        confirmation:'Как подтвердить',question:'Вопрос о товаре'}[this.orderInfo?.intent]||''
    },
    get contextHint(){
      if(this.orderConflict)return 'В сообщении указан другой номер. Проверьте выбор.'
      if(this.choice)return 'Выбрано вручную для черновиков'
      return {number:'Номер из сообщения',history:'Из недавней переписки',only:'Единственный заказ',
        active:'Единственный открытый заказ',product:'Совпадение по названию',unknown:'Номер не найден у покупателя',
        ambiguous:'Требуется уточнение',none:'Нет заказов'}[this.orderInfo?.reason]||''
    },
    get draftSource(){
      const info=this.current?.ai_draft_meta
      if(!info||!this.draft||this.draft!==this.current?.ai_draft)return ''
      const card=this.orderCards.find(o=>o.id===info.order_id)
      return this.sourceLabel(info.source)+(card?' · #'+card.number:'')
    },
    get connected(){return !!this.account.is_active},
    get sessionName(){return this.account.fp_username?'@'+this.account.fp_username+(this.connected?'':' · Сессия истекла'):'Нет подключения'},
    get running(){return this.state.running&&!this.state.paused},
    get periodText(){return {today:'За сегодня','7d':'За 7 дней','30d':'За 30 дней',all:'За всё время'}[this.period]},
    get activeLots(){return this.lots.filter(l=>l.is_active).length},
    get unreadChats(){return this.chats.reduce((total,c)=>total+c.unread_count,0)},
    get setupStep(){return !this.connected?0:!this.activeLots?1:!this.ai.enabled&&!this.lots.some(l=>l.is_active&&l.price_rule.enabled)?2:3},
    get stockTotal(){return this.lots.reduce((total,l)=>total+l.stock_count,0)},
    get contacts(){return this.chats.filter(c=>(this.filterChat===0||(this.filterChat===1?c.unread_count:c.needs_human))&&(c.buyer_username||'').toLowerCase().includes(this.buyer.trim().toLowerCase()))},
    get current(){return this.chats.find(c=>c.id===this.thread)},
    get feed(){return this.logs.items.filter(e=>e.id>this.cutoff&&(this.level==='Все'||e.level.toLowerCase()===this.level.toLowerCase()))},
    get filteredLots(){
      const q=this.query.trim().toLowerCase().replace(/^#/,'')
      return this.lots.filter(l=>(l.title.toLowerCase().includes(q)||l.fp_lot_id.includes(q))&&
        (this.filter===0||l.price_rule.enabled===(this.filter===1)))
    },
    get panelTitle(){return {copilot:'AI-Копилот',library:'Знания и эталоны',lot:'Настройки лота',search:'Поиск и команды',order:'Карточка заказа',news:'Уведомления',reply:this.editor.id?'Изменить автоответ':'Новый автоответ'}[this.panel]||''},
    status(s){return statuses[s?.toLowerCase()]||[s,'']},
    duration(s){return s&&s%60===0?s/60+' мин':s+' с'},
    initial(c){return c?.buyer_username?.[0]?.toUpperCase()||'?'},
    metric(key){
      const v=this.stats[key]
      return v==null?'—':key==='average_margin_percent'?num.format(v)+' %':money(v)
    },
    hasRange(l){return l.price_rule.min_price!=null&&l.price_rule.max_price!=null},
    position(l){
      const {min_price:a,max_price:b}=l.price_rule
      return a===b?50:Math.max(0,Math.min(100,(l.current_price-a)*100/(b-a)))
    },
    notify(message,bad=false){
      const id=++toastId
      this.toasts.push({id,message,bad})
      setTimeout(()=>this.toasts=this.toasts.filter(t=>t.id!==id),4000)
    },
    go(i){
      if(i!==4) this.forget()
      this.mobile=false; this.tab=i; window.scrollTo(0,0)
      this.refresh()
    },
    openPanel(type){
      focusBack=document.activeElement
      this.panel=type;this.$refs.panel.scrollTop=0
      this.$nextTick(()=>this.$refs.panel.focus())
      if(type==='news') this.refresh()
    },
    closePanel(){
      if(!this.panel||this.busy) return
      if(this.panel==='lot')this.resetDrawer()
      this.panel=''
      this.$nextTick(()=>focusBack?.focus())
    },
    openChat(id,orderId=null){
      if(this.thread!==id)this.question=''
      this.thread=id;this.messages=[];this.orderInfo={};this.preview=null;this.useChat=false
      this.choice=orderId?String(orderId):''
      this.draft=!orderId||this.current?.ai_draft_meta?.order_id===orderId?this.current?.ai_draft||'':''
      if(id)this.brainTab='orders'
      this.$nextTick(()=>{this.$refs.brain.scrollTop=0})
      return this.refresh()
    },
    async openOrderChat(order){
      if(this.busy||!order)return
      this.busy='order'
      const tab=this.tab
      try{
        const r=await api('orders/'+order.id+'/chat')
        if(this.tab!==tab)return
        this.busy='';this.closePanel()
        this.filterChat=0;this.buyer='';this.isRules=false;this.brainOpen=false
        this.mobile=false;this.tab=2;window.scrollTo(0,0)
        await this.openChat(r.thread_id,r.order_id)
        if(this.orderConflict)this.notify('Покупатель упомянул другой заказ. Проверьте номер.',true)
      }catch(e){this.notify(e.message,true)}
      finally{this.busy=''}
    },
    pasteSecret(e,key){
      const value=e.clipboardData.getData('text/plain').trim()
      credentials[key]=key==='key'?cleanSession(value):value
      if(key==='key'&&!credentials.key)this.notify('Нужно одно значение golden_key',true)
      this.hasKey=!!credentials.key; this.hasProxy=!!credentials.proxy
    },
    forget(key){
      if(!key||key==='key'){credentials.key='';this.hasKey=false}
      if(!key||key==='proxy'){credentials.proxy='';this.hasProxy=false}
    },
    addTags(key,el){
      const list=el.value.split(',').map(w=>w.trim()).filter(Boolean)
      this.editor[key]=[...new Set([...this.editor[key],...list])]
      el.value=''
    },
    editLot(l,section=0){
      const r=l.price_rule
      this.editor={...l,...r,min:rub(r.min_price),max:rub(r.max_price),unit:r.step_percent?'%':'₽',
        step:r.step_percent??rub(r.step_rub),include_keywords:[...r.include_keywords],exclude_keywords:[...r.exclude_keywords]}
      this.resetDrawer();this.section=section;this.openPanel('lot')
      if(section===0)this.loadRadar()
    },
    toggleLot(l){
      if(!l.price_rule.enabled&&!this.hasRange(l)){this.editLot(l);this.editor.enabled=true}
      else this.act('toggleLot',l)
    },
    editReply(r){
      this.editor=r?{...r,trigger_keywords:[...r.trigger_keywords]}:
        {name:'',response_text:'',trigger_keywords:[],cooldown_sec:300,enabled:false,priority:0}
      this.openPanel('reply')
    },
    draw(){
      if(this.tab!==0||!window.Chart) return
      const days=this.stats.daily||[], key=this.chartMetric+JSON.stringify(days)
      if(key===chartKey&&chart){chart.resize();return}
      chart?.destroy();chart=null;chartKey=key
      if(days.length) chart=makeChart(this.$refs.graph,chartDays(days),this.chartMetric)
    },
    async refresh(poll=false,force=false){
      const id=++seq
      if(force) this.cutoff=0
      try{
        const [account,state,logs]=await Promise.all([api('account'),api('scheduler/status'),
          poll&&this.frozen?this.logs:api('logs?limit=100')])
        if(id!==seq) return
        Object.assign(this,{account,state,logs})
        const data={}
        if(this.connected){
          const paths={lots:'lots',chats:'chats',ai:'ai/settings'}
          if(this.tab===0) Object.assign(paths,{stats:'analytics/summary?period='+this.period,orders:'orders?limit=50',issues:'attention'})
          if(this.tab===2){
            paths.rules='autoreplies'
            if(this.thread){
              paths.messages='chats/'+this.thread+'/messages'
              paths.orderInfo='chats/'+this.thread+'/assistant'
            }
          }
          await Promise.all(Object.entries(paths).map(async([k,p])=>{data[k]=await api(p)}))
          if(id!==seq) return
        }else Object.assign(data,{stats:{},orders:[],lots:[],chats:[],messages:[],rules:[],thread:null,orderInfo:{},choice:'',useChat:false,preview:null})
        if(id!==seq) return
        const scroll=this.busy==='suggest'||data.messages?.at(-1)?.id!==this.messages.at(-1)?.id
        const priorDraft=this.current?.ai_draft
        Object.assign(this,data)
        this.updateAutomation()
        if(data.orderInfo&&this.choice&&!this.orderCard)this.choice=''
        if(this.thread && priorDraft!==this.current?.ai_draft && (!this.draft || this.draft===priorDraft)){
          const fits=!this.choice||Number(this.choice)===this.current?.ai_draft_meta?.order_id
          this.draft=fits?this.current?.ai_draft||'':''
        }
        this.fault=''
        this.updated=time(Date.now())
        this.$nextTick(()=>{
          this.draw()
          const box=this.$refs.history
          if(scroll&&box)requestAnimationFrame(()=>{box.scrollTop=box.scrollHeight})
        })
      }catch(e){
        if(id===seq){this.fault=e.message;if(!poll)this.notify(e.message,true)}
      }finally{if(id===seq)this.loading=false}
    },
    async act(kind,l){
      if(this.busy) return
      this.busy=kind
      const r=this.editor
      let note='Изменения сохранены',close=false
      try{
        switch(kind){
          case 'pause':
            await api('scheduler/'+(this.state.paused?'resume':'pause'),'POST')
            note=this.state.paused?'Автопилот включён':'Автопилот на паузе'
            break
          case 'mode':
            if(this.state.dry_run&&!confirm('Разрешить реальные изменения цен для правил без Dry Run?')) return
            await api('scheduler/dry-run','PATCH',{dry_run:!this.state.dry_run})
            break
          case 'connect':{
            if(!credentials.key)return
            const request=api('account/connect','POST',{golden_key:credentials.key,user_agent:this.ua,proxy_url:credentials.proxy||null})
            this.forget()
            // Show imported rows while rate-limited chat history is still loading.
            const initial=this.account.last_sync_at
            const progress=setInterval(async()=>{
              await this.refresh(true)
              if(this.busy==='connect' && this.tab===4 && this.account.last_sync_at!==initial && this.activeLots)
                this.tab=1
            },4000)
            try{
              const result=await request
              if(this.tab===4)this.tab=1
              note='Подключено. '+this.syncSummary(result.sync)
            }finally{clearInterval(progress)}
            break
          }
          case 'sync':{
            const result=await api('account/sync-lots','POST')
            note=this.syncSummary(result)
            break
          }
          case 'run':{
            const result=await api('repricer/run-now','POST')
            note='Проверено '+result.checked+' · обновлено '+result.updated+' · в тестовом режиме '+result.simulated
            break
          }
          case 'cost':
            await api('lots/'+l.id,'PATCH',{cost_price:minor(this.costs[l.id])})
            delete this.costs[l.id]
            break
          case 'toggleLot':
            await api('lots/'+l.id,'PATCH',{enabled:!l.price_rule.enabled})
            break
          case 'lot':
            await api('lots/'+r.id,'PATCH',{min_price:minor(r.min),max_price:minor(r.max),
              step_rub:r.unit==='₽'?minor(r.step):null,step_percent:r.unit==='%'&&r.step!==''?r.step:null,
              include_keywords:r.include_keywords,exclude_keywords:r.exclude_keywords,
              only_online:r.only_online,target_position:r.target_position,ignore_dumpers_percent:r.ignore_dumpers_percent,
              marketplace_fee_percent:r.marketplace_fee_percent===''?null:r.marketplace_fee_percent,
              withdrawal_fee_percent:r.withdrawal_fee_percent,min_profit_rub:r.min_profit_rub,
              auto_deactivate_on_empty:r.auto_deactivate_on_empty,auto_bump_enabled:r.auto_bump_enabled,auto_delivery_enabled:r.auto_delivery_enabled,
              delivery_template:r.delivery_template,description:r.description,ai_instructions:r.ai_instructions,
              floor_strategy:r.floor_strategy,dry_run:r.dry_run,enabled:r.enabled})
            close=true;note='Настройки лота сохранены'
            break
          case 'send':{
            const thread=this.thread
            if(!thread||!this.draft.trim())return
            const draft_ref=this.draft.trim()===this.current?.ai_draft?this.current?.ai_draft_meta?.ref:null
            await api('chats/'+thread+'/reply','POST',{text:this.draft,draft_ref})
            if(thread===this.thread)this.draft=''
            note='Сообщение отправлено'
            break
          }
          case 'toggleReply':
            await api('autoreplies/'+l.id,'PATCH',{enabled:!l.enabled})
            break
          case 'reply':{
            const {id,...payload}=r
            if(!r.trigger_keywords.length)throw Error('Добавьте хотя бы один триггер')
            await api('autoreplies'+(id?'/'+id:''),id?'PATCH':'POST',payload)
            close=true;note='Правило автоответа сохранено'
            break
          }
          case 'delete':
            if(!confirm('Удалить правило автоответа?'))return
            await api('autoreplies/'+l.id,'DELETE')
            note='Правило удалено'
            break
          case 'read':
            await api('logs/read-all','POST')
            note='Все события прочитаны'
            break
          default:
            note=await this.automationAction(kind,l)
            if(!note)return
        }
        this.notify(note)
        await this.refresh()
      }catch(e){
        this.notify(e.message,true)
        if(e.status===401||e.status===409||kind==='connect')await this.refresh(true)
      }finally{this.busy='';if(close)this.closePanel()}
    }
  }
}))
