// Secrets stay in this closure. Neither pasted products nor tokens become DOM values.
function cleanSession(value) {
  const clean=s=>s.trim().replace(/^["']+|["']+$/g,'').trim()
  const header=/^cookie\s*:/i.test(clean(value))
  const raw=clean(value).replace(/^cookie\s*:\s*/i,'')
  const keys=[...raw.matchAll(/(?:^|;)\s*golden_key\s*=\s*([^;]*)/g)]
  if (keys.length>1 || (!keys.length && (header || /[;=]/.test(raw.replace(/=+$/,''))))) return ''
  return clean(keys.length?keys[0][1]:raw)
}

function automation() {
  let audio,clock,previousAlerts,lastLog,apiKey,items=[],lookup=0
  const actions=[
    ['run','Запустить репрайсер'],['bump','Поднять лоты сейчас'],
    ['mode','Переключить Dry Run'],['sync','Синхронизировать с FunPay']
  ]
  return {
    brainTab:'orders',orderInfo:{},choice:'',useChat:false,
    sourceLabel(key){
      return {facts:'По данным заказа',guide:'Инструкция лота',model:'Ответ ИИ',rule:'Правило магазина',
        review:'Нужна проверка',human:'Передача продавцу',clarify:'Уточнение заказа'}[key]||'Черновик'
    },
    deliveryLabel(o={}){
      return {queued:'В очереди на выдачу',sent:'Отправлено в чат',reserved:'Отправку нужно проверить',
        empty:'Склад пуст',manual:'Нет отметки о выдаче',none:'Выдача не зафиксирована'}[o.delivery]
    },
    deliveryTint(o={}){
      return o.delivery==='sent'?'positive':['reserved','empty'].includes(o.delivery)?'amber':'info'
    },
    openAssistant(){
      this.brainTab='orders'
      this.showBrain(false)
    },
    changeChoice(){
      this.preview=null
      if(this.draft===this.current?.ai_draft)this.draft=''
    },
    draftFor(action){
      if(this.current?.needs_human||!this.thread||this.orderConflict)return
      this.act('suggest',action)
    },
    editGuide(){
      const lot=this.lots.find(l=>l.id===this.orderCard?.lot_id)
      if(lot)this.editLot(lot,3)
    },
    async simulate(text){
      this.useChat=!!this.thread;this.question=text
      await this.act('test')
    },
    ai:{},brain:{},dirty:false,keyStatus:'',brainOpen:false,filterChat:0,question:'',preview:null,
    nudge:null,nudgeDirty:false,sound:false,now:Date.now(),chartMetric:'net_profit',
    section:0,stock:null,stockLines:0,competitors:null,radarError:'',improved:null,
    term:'',results:[],cursor:0,searching:false,selectedOrder:null,
    setupAutomation(){clock=setInterval(()=>{if(this.panel==='lot') this.now=Date.now()},1000)},
    stopAutomation(){clearInterval(clock);audio?.close();apiKey=undefined;items=[]},
    toggleSound(){
      try{
        audio??=new AudioContext()
        audio.resume()
        this.sound=!this.sound
        if(this.sound)this.chime(false)
      }catch{this.notify('Браузер не поддерживает звук',true)}
    },
    chime(urgent){
      if(!this.sound)return
      const start=audio.currentTime
      for(const [i,hz] of (urgent?[784,523]:[523,784]).entries()){
        const tone=audio.createOscillator(),gain=audio.createGain(),t=start+i*.13
        tone.frequency.value=hz
        gain.gain.setValueAtTime(.0001,t)
        gain.gain.exponentialRampToValueAtTime(.07,t+.015)
        gain.gain.exponentialRampToValueAtTime(.0001,t+.4)
        tone.connect(gain).connect(audio.destination)
        tone.start(t);tone.stop(t+.42)
      }
    },
    updateAutomation(){
      if(!this.connected){
        this.ai={};this.dirty=false;apiKey=undefined;this.keyStatus=''
        previousAlerts=undefined;lastLog=undefined
      }
      if(!this.dirty)this.brain={...this.ai}
      if(!this.nudgeDirty)this.nudge=this.account.nudge_hours||null
      const alerts=this.chats.filter(c=>c.needs_human).map(c=>c.id)
      if(previousAlerts && alerts.some(id=>!previousAlerts.includes(id)))this.chime(true)
      else if(lastLog!=null && this.logs.items.some(l=>l.id>lastLog&&l.event_type==='order_new'))this.chime(false)
      previousAlerts=alerts;lastLog=this.logs.items[0]?.id||0
    },
    syncSummary(s){
      const parts={orders:'заказы',lots:'лоты',chats:'чаты'}
      if(s.errors.length)this.notify('Не обновились '+s.errors.map(v=>parts[v]||v).join(', '),true)
      return 'Лоты · '+s.synced+'   Заказы · '+s.orders+'   Диалоги · '+s.chats
    },
    showBrain(settings=true){
      if(settings)this.brainTab='settings'
      if(!this.connected){this.go(4);return}
      this.isRules=false;this.brainOpen=matchMedia('(max-width:1240px)').matches;this.go(2)
      this.$nextTick(()=>{this.$refs.brain.scrollTop=0;this.$refs.brain.scrollIntoView({block:'nearest'})})
    },
    setKey(value){
      apiKey=value.trim();this.keyStatus=apiKey?'Ключ вставлен':'Ключ будет удалён'
      this.dirty=true
    },
    pasteStock(e){
      items=e.clipboardData.getData('text/plain').split(/\r?\n/).map(x=>x.trim()).filter(Boolean)
      this.stockLines=items.length
    },
    resetDrawer(){
      items=[];this.stockLines=0;this.stock=null;this.improved=null
      this.competitors=null;this.radarError='';this.section=0
    },
    countdown(date){
      if(!date)return 'Готово'
      const at=Date.parse(/[zZ]|[+-]\d\d:\d\d$/.test(date)?date:date+'Z')
      const s=Math.ceil((at-this.now)/1000)
      return s>0?[Math.floor(s/3600),Math.floor(s/60)%60,s%60].map(v=>String(v).padStart(2,'0')).join(':'):'Готово'
    },
    async loadRadar(){
      const id=this.editor.id
      this.competitors=null;this.radarError=''
      try{
        const data=await api('lots/'+id+'/radar')
        if(this.editor.id===id)this.competitors=data
      }catch(e){
        if(this.editor.id===id)this.radarError=e.message
        if(e.status===401)await this.refresh(true)
      }
    },
    async loadStock(){
      const id=this.editor.id
      const stock=await api('lots/'+id+'/stock')
      if(this.editor.id===id)this.stock=stock
    },
    async copy(value){
      try{await navigator.clipboard.writeText(value);this.notify('Скопировано')}
      catch{this.notify('Копирование недоступно. Выделите текст вручную.',true)}
    },
    openSearch(){
      if(this.busy||this.panel)return
      this.mobile=false;this.term='';this.openPanel('search');this.find()
      this.$nextTick(()=>this.$refs.term.focus())
    },
    async find(value=this.term){
      // Discard the old commands synchronously. Debounce only the network call:
      // a fast Enter after typing must never launch a stale price or bump action.
      const seq=++lookup,q=value.trim().toLowerCase()
      const rows=actions.filter(([,name])=>name.toLowerCase().includes(q))
        .map(([kind,title])=>({kind,title,hint:'Команда'}))
      this.cursor=0;this.results=rows;this.searching=!!q&&this.connected
      if(!this.searching)return
      try{
        await new Promise(resolve=>setTimeout(resolve,120))
        if(seq!==lookup||this.panel!=='search')return
        const data=await api('search?q='+encodeURIComponent(q))
        if(seq!==lookup||this.panel!=='search')return
        this.results=rows.concat(
          data.lots.map(l=>({kind:'lot',id:l.id,title:l.title,hint:'Лот #'+l.fp_lot_id})),
          data.orders.map(o=>({kind:'order',order:o,title:'#'+o.fp_order_id+' · '+(o.buyer_username||'')+' '+o.title,hint:'Заказ'})),
          data.chats.map(c=>({kind:'buyer',id:c.id,title:c.buyer_username,hint:'Покупатель'})))
      }catch(e){if(seq===lookup)this.notify(e.message,true)}
      finally{if(seq===lookup)this.searching=false}
    },
    moveCursor(step){
      const n=this.results.length
      if(!n)return
      this.cursor=(this.cursor+step+n)%n
      this.$refs.hits.querySelectorAll('button')[this.cursor]?.scrollIntoView({block:'nearest'})
    },
    choose(row){
      if(!row||this.busy||(this.panel==='search'&&!this.results.includes(row)))return
      if(row.kind==='order'){this.selectedOrder=row.order;this.panel='order';return}
      this.closePanel()
      if(!this.connected&&row.kind!=='mode'){this.go(4);return}
      if(row.kind==='buyer'){
        this.isRules=false;this.brainOpen=false;this.filterChat=0;this.buyer=''
        this.tab=2;this.openChat(row.id)
      }else if(row.kind==='lot'){
        const lot=this.lots.find(l=>l.id===row.id)
        if(lot)this.editLot(lot)
        else this.notify('Обновите список лотов',true)
      }else this.act(row.kind)
    },
    async automationAction(kind,item){
      const lot='lots/'+this.editor.id,thread=this.thread
      switch(kind){
        case 'bump':{
          if(!confirm('Поднять активные лоты на FunPay? Это действие выполняется и в Dry Run.'))return
          const r=await api('lots/bump-now','POST')
          return 'Поднято категорий · '+r.raised+'   На паузе · '+(r.cooldown+r.skipped)+'   Ошибок · '+r.failed
        }
        case 'nudge':
          await api('account/preferences','PATCH',{nudge_hours:this.nudge||null})
          this.nudgeDirty=false;return 'Напоминания сохранены'
        case 'stock':{
          const r=await api(lot+'/stock/bulk','POST',{items})
          items=[];this.stockLines=0;await this.loadStock()
          return 'Добавлено · '+r.added+'   Дубликатов · '+r.duplicates
        }
        case 'discard':
          if(!confirm('Удалить товар со склада без возможности восстановления?'))return
          await api('stock/'+item.id,'DELETE');await this.loadStock()
          return 'Товар удалён'
        case 'improve':
          this.improved=await api('ai/improve-lot/'+this.editor.id,'POST')
          return 'Рекомендации готовы'
        case 'brain':{
          if(this.brain.enabled&&this.brain.auto_send&&!(this.ai.enabled&&this.ai.auto_send)
            &&!confirm('Разрешить ИИ отправлять реальные сообщения покупателям?'))return
          this.ai=await api('ai/settings','POST',{...this.brain,api_key:apiKey})
          this.dirty=false;apiKey=undefined;this.keyStatus='';this.preview=null
          return 'Настройки ИИ сохранены'
        }
        case 'test':{
          this.preview=null
          const question=this.question,useChat=this.useChat,choice=this.choice
          const answer=await api('ai/test','POST',{question,
            thread_id:useChat?thread:null,order_id:useChat&&choice?Number(choice):null})
          if(thread!==this.thread||this.question!==question||this.choice!==choice||this.useChat!==useChat)return
          this.preview=answer
          this.$nextTick(()=>this.$refs.preview?.scrollIntoView({block:'nearest'}))
          return 'Ответ получен за '+answer.elapsed_ms+' мс'
        }
        case 'suggest':{
          if(this.draft && this.draft!==this.current?.ai_draft && !confirm('Заменить ваш текст черновиком ИИ?'))return
          const result=await api('chats/'+thread+'/ai-suggest','POST',{
            order_id:this.choice?Number(this.choice):null,action:item||'reply'
          })
          if(this.thread===thread){
            this.draft=result.draft;this.brainOpen=false
            this.$nextTick(()=>{
              this.$refs.composer?.focus({preventScroll:true})
              const box=this.$refs.history
              if(box)box.scrollTop=box.scrollHeight
            })
          }
          return result.needs_human?'Диалог требует внимания':'Черновик готов'
        }
        case 'resumeAI':
          await api('chats/'+thread+'/resume-ai','POST')
          if(this.thread===thread)this.draft=''
          return 'Автоматизация возобновлена для новых сообщений'
      }
    }
  }
}

function ownerTools(){
  return {
    probing:false,probeSteps:[],
    probeLabel(s){
      const labels={profile:'Сессия',lots:'Лоты',offerEdit:'Форма лота',market:'Витрина',orders:'Заказы',chats:'Чаты'}
      return ({ok:'✓ ',warning:'! ',error:'× '})[s.status]+labels[s.step]
    },
    async liveProbe(){
      this.probing=true;this.probeSteps=[]
      try{this.probeSteps=(await api('account/live-probe','POST')).steps}
      catch(e){this.notify(e.message,true)}
      finally{this.probing=false}
    },
    issues:[],copilot:[],promptText:'',articles:[],examples:[],blockedList:[],aiStats:{},
    articleId:null,entry:{title:'',content:'',keywords:'',lot_id:''},pendingOwner:false,
    async owner(path,body,method='POST'){
      if(this.pendingOwner)return
      this.pendingOwner=true
      try{
        const result=await api(path,method,body)
        if(this.panel==='copilot'){
          this.copilot=(await api('ai/copilot')).reverse()
          this.promptText=''
        }
        if(this.panel==='library')await this.library()
        if(path.startsWith('ai/knowledge')){
          this.articleId=null
          this.entry={title:'',content:'',keywords:'',lot_id:''}
        }
        if(path.startsWith('stock/'))await this.loadStock()
        this.notify(result?.latency_ms!=null?result.model+' · '+result.latency_ms+' мс':result?.name||'Готово')
        await this.refresh()
      }catch(e){this.notify(e.message,true)}
      finally{this.pendingOwner=false}
    },
    async library(){
      this.openPanel('library')
      try{
        const data=await Promise.all(['ai/knowledge','ai/examples','blacklist','ai/stats'].map(x=>api(x)))
        ;[this.articles,this.examples,this.blockedList,this.aiStats]=data
      }catch(e){this.notify(e.message,true)}
    },
    async openCopilot(){
      if(!this.connected)return this.go(4)
      this.openPanel('copilot')
      try{this.copilot=(await api('ai/copilot')).reverse()}catch(e){this.notify(e.message,true)}
    },
    focusIssue(row){
      if(row.kind==='buyer')return this.choose(row)
      if(row.kind==='review')return this.notify(row.draft)
      const lot=this.lots.find(l=>l.id===row.id)
      if(!lot)return this.go(1)
      if(row.kind==='cost'){this.go(1);this.query=lot.title;this.filter=0;return}
      this.editLot(lot,1)
      this.loadStock().catch(e=>this.notify(e.message,true))
    },
    editArticle(a){
      this.articleId=a.id
      this.entry={title:a.title,content:a.content,keywords:a.keywords,lot_id:a.lot_id||'',is_active:a.is_active}
      this.$refs.panel.scrollTop=0
    },
    example(){
      const question=this.messages.filter(m=>m.direction==='incoming').at(-1)?.text
      if(question&&this.draft.trim())this.owner('ai/examples',{question,answer:this.draft})
    }
  }
}
