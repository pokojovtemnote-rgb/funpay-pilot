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
  if (!response.ok || !result) throw Error(typeof result?.detail==='string' ? result.detail : 'Не удалось получить данные сервера')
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

function makeChart(canvas,days) {
  const ctx=canvas.getContext('2d')
  const mono={family:'JetBrains Mono, monospace',size:11}
  const grid={color:'rgba(255,255,255,0.05)',drawTicks:false}
  const ticks={font:mono,color:'#9297a6',padding:10,maxRotation:0,maxTicksLimit:7}
  return new Chart(ctx,{
    type:'line',
    data:{labels:days.map(d=>d.date.split('-').reverse().join('.')),datasets:[{
      data:days.map(d=>d.net_profit/100),fill:true,tension:0.35,borderColor:'#10B981',borderWidth:2.5,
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
        bodyColor:'#52dbaf',callbacks:{label:i=>num.format(i.parsed.y)+' ₽'}}},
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
    titles:['Аналитика','Лоты и репрайсер','Чат и автоответчик','Живой лог','Аккаунт и защита'],
    tab:0,mobile:false,panel:'',loading:true,busy:'',fault:'',updated:'',toasts:[],
    state:{dry_run:true},account:{},logs:{items:[],unread_count:0},frozen:false,level:'Все',cutoff:0,
    stats:{},orders:[],periods,period:'7d',query:'',filter:0,lots:[],costs:{},editor:{},
    chats:[],messages:[],rules:[],buyer:'',thread:null,draft:'',isRules:false,
    ua:'',hasKey:false,hasProxy:false, money,rub,tone,time,
    init(){
      this.refresh()
      timer=setInterval(()=>{if(!document.hidden&&!this.busy) this.refresh(true)},15000)
    },
    destroy(){clearInterval(timer);chart?.destroy();this.forget()},
    get connected(){return !!this.account.is_active},
    get sessionName(){return this.account.fp_username?'@'+this.account.fp_username+(this.connected?'':' · Сессия истекла'):'Нет подключения'},
    get running(){return this.state.running&&!this.state.paused},
    get periodText(){return {today:'За сегодня','7d':'За 7 дней','30d':'За 30 дней',all:'За всё время'}[this.period]},
    get activeLots(){return this.lots.filter(l=>l.is_active).length},
    get unreadChats(){return this.chats.reduce((total,c)=>total+c.unread_count,0)},
    get contacts(){return this.chats.filter(c=>(c.buyer_username||'').toLowerCase().includes(this.buyer.trim().toLowerCase()))},
    get current(){return this.chats.find(c=>c.id===this.thread)},
    get feed(){return this.logs.items.filter(e=>e.id>this.cutoff&&(this.level==='Все'||e.level.toLowerCase()===this.level.toLowerCase()))},
    get filteredLots(){
      const q=this.query.trim().toLowerCase().replace(/^#/,'')
      return this.lots.filter(l=>(l.title.toLowerCase().includes(q)||l.fp_lot_id.includes(q))&&
        (this.filter===0||l.price_rule.enabled===(this.filter===1)))
    },
    get panelTitle(){return {lot:'Настроить правило',news:'Уведомления',reply:this.editor.id?'Изменить автоответ':'Новый автоответ'}[this.panel]||''},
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
      this.panel=type
      this.$nextTick(()=>this.$refs.panel.focus())
      if(type==='news') this.refresh()
    },
    closePanel(){
      if(!this.panel||this.busy) return
      this.panel=''
      this.$nextTick(()=>focusBack?.focus())
    },
    openChat(id){
      this.thread=id;this.messages=[];this.draft=''
      this.refresh()
    },
    pasteSecret(e,key){
      credentials[key]=e.clipboardData.getData('text/plain').trim()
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
    editLot(l){
      const r=l.price_rule
      this.editor={...l,...r,min:rub(r.min_price),max:rub(r.max_price),unit:r.step_percent?'%':'₽',
        step:r.step_percent??rub(r.step_rub),include_keywords:[...r.include_keywords],exclude_keywords:[...r.exclude_keywords]}
      this.openPanel('lot')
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
      const days=this.stats.daily||[], key=JSON.stringify(days)
      if(key===chartKey&&chart){chart.resize();return}
      chart?.destroy();chart=null;chartKey=key
      if(days.length) chart=makeChart(this.$refs.graph,days)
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
          const paths={lots:'lots',chats:'chats'}
          if(this.tab===0) Object.assign(paths,{stats:'analytics/summary?period='+this.period,orders:'orders?limit=50'})
          if(this.tab===2){
            paths.rules='autoreplies'
            if(this.thread) paths.messages='chats/'+this.thread+'/messages'
          }
          await Promise.all(Object.entries(paths).map(async([k,p])=>{data[k]=await api(p)}))
          if(id!==seq) return
          if(data.messages?.some(m=>m.direction==='outgoing')){
            const response=await fetch('/ui/chats/'+this.thread+'/auto-ids')
            if(response.ok){
              const ids=new Set(await response.json())
              data.messages.forEach(m=>m.auto=ids.has(m.id))
            }
          }
        }else Object.assign(data,{stats:{},orders:[],lots:[],chats:[],messages:[],rules:[],thread:null})
        if(id!==seq) return
        const scroll=data.messages?.at(-1)?.id!==this.messages.at(-1)?.id
        Object.assign(this,data)
        this.fault=''
        this.updated=time(Date.now())
        this.$nextTick(()=>{
          this.draw()
          const box=this.$refs.history
          if(scroll&&box) box.scrollTop=box.scrollHeight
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
            await request
            this.tab=1;note='Аккаунт подключён. Синхронизируйте лоты.'
            break
          }
          case 'sync':{
            const result=await api('account/sync-lots','POST')
            note='Синхронизировано лотов — '+result.synced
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
              floor_strategy:r.floor_strategy,dry_run:r.dry_run,enabled:r.enabled})
            close=true;note='Правило репрайсера сохранено'
            break
          case 'send':{
            const thread=this.thread
            if(!thread||!this.draft.trim())return
            await api('chats/'+thread+'/reply','POST',{text:this.draft})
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
        }
        this.notify(note)
        await this.refresh()
      }catch(e){this.notify(e.message,true)}
      finally{this.busy='';if(close)this.closePanel()}
    }
  }
}))
