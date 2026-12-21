const $ = id => document.getElementById(id)
let current = '', rows = [], checkout = false, busy = false, touring = false, version = '', sequence = 0, connected = false
const sleep = ms => new Promise(r => setTimeout(r, ms))
function add(parent, tag, text, cls=''){
  const node = document.createElement(tag)
  node.textContent = text
  node.className = cls
  parent.append(node)
  return node
}
const selected = () => rows.find(r => r.id === current)

const CAUSES = {card_declined:'card declined', insufficient_funds:'insufficient funds',
  payment_timed_out:'bank timed out, money may be debited', bank_technical_error:'bank technical error, money may be debited',
  payment_cancelled:'customer cancelled', checkout_failed:'checkout did not complete'}
const ACTIONS = {retry_link:'resend a payment link', another_method:'suggest another payment method', wait:'wait, do not ask for payment yet'}

// Turn stored timeline lines into plain English; the raw line stays visible as a small tag.
function humanize(line){
  let m
  if(line === 'Simulation started') return ['🛒 Simulated ₹1,499 order created', 'info']
  if(line === 'Razorpay test order created') return ['🛒 Razorpay test order created (₹1,499)', 'info']
  if((m = line.match(/^payment\.failed · (\w+) · attempt (\d)\/2/))) return [`❌ Payment failed: ${CAUSES[m[1]] || m[1]} (attempt ${m[2]} of 2)`, 'fail']
  if((m = line.match(/^(LLM.*?|Rule fallback.*?) · (\w+) · (.*)$/))){
    const who = m[1].startsWith('LLM') ? (m[1].includes('override') ? 'Policy overrode the AI' : 'AI decided') : 'Fallback rules decided'
    return [`🤖 ${who}: ${ACTIONS[m[2]] || m[2]}`, 'decision', m[3]]
  }
  if(line === 'One payment link created') return ['🔗 Created one payment link', 'info']
  if(line === 'Simulated WhatsApp message delivered') return ['💬 Sent the customer a WhatsApp message', 'info']
  if(line.startsWith('Duplicate webhook ignored')) return ['🛡️ Duplicate webhook detected and ignored, nothing re-sent', 'guard']
  if((m = line.match(/^(order\.paid|payment_link\.paid) · recovered/))) return [m[1] === 'payment_link.paid' ? '✅ Customer paid via the link: recovered, follow-ups stopped' : '✅ Payment received: recovered, follow-ups stopped', 'ok']
  if(line.endsWith('ignored · already recovered')) return ['🛡️ Late event ignored, already recovered', 'guard']
  if(line === 'Cancellation queued for outstanding link') return ['🧹 Cancelling the now-unused payment link', 'info']
  if((m = line.match(/^Payment link · (\w+)/))) return [`🧹 Payment link ${m[1]}`, 'info']
  if(line === 'Delivery blocked · paid during recovery') return ['🛡️ Message blocked: customer paid while the AI was deciding', 'guard']
  if(line === 'Failure ignored · two attempts reached') return ['🛡️ Stopped: 2-attempt limit reached, no more messages', 'guard']
  if(line.startsWith('Gateway unavailable')) return ['⏳ Razorpay API unavailable, retrying in 30s', 'info']
  return [line, 'info']
}

function outcome(c){
  if(!c) return null
  const r = baseOutcome(c)
  if(c.timeline.some(([,l])=>l.startsWith('Duplicate webhook'))) r[1] = 'Duplicate webhook ignored: still exactly one message. ' + r[1]
  return r
}
function baseOutcome(c){
  const sent = c.messages.length, last = c.messages[sent-1]
  if(c.paid && !sent) return ['ok', 'Recovered with zero messages sent. The customer paid before the agent could message them.']
  if(c.paid) return ['ok', `Recovered ₹1,499 after ${sent} message${sent>1?'s':''}. Follow-ups stopped${c.link?' and the link was settled':''}.`]
  if(last && !last.attach) return ['wait', 'Agent is waiting: no payment link sent, so the customer cannot be charged twice.']
  if(last) return ['nudge', 'Customer nudged with one payment link. Pay it from the WhatsApp panel to finish recovery.']
  if(c.attempts) return ['busy', 'Agent is deciding…']
  return ['busy', 'Waiting for a payment event…']
}

function render(){
  const c = selected()
  const sim = c?.simulated
  for(const b of document.querySelectorAll('[data-scenario]')) b.disabled = busy || touring
  $('start').disabled = busy || touring || !checkout
  $('hint').textContent = connected && !checkout ? 'Simulation only on this server' : ''
  $('duplicate').disabled = busy || touring || !sim || !c.last
  $('late').disabled = busy || touring || (sim && (c.paid || c.attempts >= 2))
  $('fail').disabled = busy || touring
  $('status').textContent = !c ? 'Ready' : c.paid ? 'Recovered' : c.attempts ? c.attempts+'/2 attempts' : 'Awaiting webhook'
  $('status').classList.toggle('paid', !!c?.paid)
  const list = $('cases')
  list.replaceChildren(new Option('New session',''))
  for(const r of rows) list.add(new Option((r.simulated?'Simulation · '+r.id.slice(-6):r.id)+(r.paid?' · Recovered':''),r.id))
  list.value = current
  const out = outcome(c)
  $('outcome').hidden = !out
  if(out){ $('outcome').className = out[0]; $('outcome').textContent = out[1] }
  const log = $('timeline'), chat = $('messages')
  log.replaceChildren()
  chat.replaceChildren()
  if(!c) add(log,'div','Run a scenario above to watch the agent work, step by step.','empty')
  for(const [stamp,line] of c?.timeline || []){
    const [text, kind, detail] = humanize(line)
    const entry = add(log,'div','','event '+kind)
    add(entry,'time',new Date(stamp).toLocaleTimeString())
    add(entry,'div',text)
    if(detail) add(entry,'div','Why: '+detail,'why')
    add(entry,'code',line,'raw')
  }
  if(!c?.messages.length) add(chat,'div',c?.paid?'No message was needed. The customer was never bothered.':'Messages the agent sends will appear here.','empty')
  for(const msg of c?.messages || []){
    const bubble = add(chat,'div','','bubble')
    add(bubble,'b','Store · via RecoverAI')
    add(bubble,'div',msg.text)
    if(!msg.attach) { add(bubble,'small','No payment link attached','note'); continue }
    if(!c.url) continue
    if(c.paid){ add(bubble,'small','Link settled ✓','note'); continue }
    if(sim) add(bubble,'button','Pay ₹1,499 via this link (simulated)','pay').onclick = ()=>run('pay')
    else if(c.url.startsWith('https://')){
      const link = add(bubble,'a','Open test payment link ↗','pay')
      link.href=c.url
      link.target='_blank'
      link.rel='noopener noreferrer'
    }
  }
  log.scrollTop=log.scrollHeight
}
async function request(path,method='GET'){
  const res=await fetch('/api/'+path,{method})
  const data=await res.json()
  if(!res.ok) throw Error(data.detail || 'Request failed')
  return data
}
async function refresh(){
  const n=++sequence
  try{
    const data=await request('cases')
    if(n!==sequence) return
    connected=true
    $('connection').textContent='Connected'
    $('connection').className='right on'
    const next=JSON.stringify(data)
    if(next===version) return
    if(!version) current=data.cases[0]?.id || ''
    version=next
    rows=data.cases
    checkout=data.checkout
    render()
  }catch{
    $('connection').textContent=connected?'Reconnecting…':'Waking the free server, up to a minute…'
    $('connection').className='right'
  }
}
async function openCheckout(order){
  if(!window.Razorpay) await new Promise((resolve,reject)=>{
    const s=document.createElement('script')
    s.src='https://checkout.razorpay.com/v1/checkout.js'
    s.onload=resolve
    s.onerror=()=>reject(Error('Checkout could not load. Check network settings.'))
    document.head.append(s)
  })
  const r=new Razorpay({key:order.key,order_id:order.id,amount:order.amount,currency:'INR',
    name:'RecoverAI · Test only',description:'Use only test payment details',
    prefill:{email:'demo@example.com',contact:'9000090000'},readonly:{email:true,contact:true},
    retry:{enabled:false},handler:refresh})
  r.on('payment.failed',refresh)
  r.open()
}
async function run(action, reason=$('reason').value){
  if(busy) return
  busy=true
  $('notice').textContent=''
  render()
  try{
    const oid=selected()?.simulated ? '?oid='+encodeURIComponent(current) : ''
    const q=['fail','late'].includes(action)?(oid?'&':'?')+'reason='+reason:''
    const data=await request(action==='start'?'start':'sim/'+action+oid+q,'POST')
    current=data.id
    await refresh()
    if(action==='start') await openCheckout(data)
  }catch(e){$('notice').textContent=e.message}
  finally{busy=false;render()}
}
async function until(pred, ms=30000){
  const end=Date.now()+ms
  while(Date.now()<end){
    await refresh()
    const c=selected()
    if(c && pred(c)) return true
    await sleep(800)
  }
  return false
}
const decided = c => c.paid || c.messages.length || c.timeline.some(([,l])=>l.startsWith('Delivery blocked'))
async function scenario(name){
  if(touring) return
  touring=true
  current=''
  render()
  try{
    if(name==='declined') await run('fail','card_declined')
    if(name==='timeout') await run('fail','payment_timed_out')
    if(name==='late') await run('late','card_declined')
    if(name==='duplicate'){
      await run('fail','card_declined')
      await until(decided)
      await run('duplicate')
    }
    await until(decided)
    document.querySelector('.panels').scrollIntoView({behavior:'smooth',block:'start'})
  }finally{touring=false;render()}
}
for(const b of document.querySelectorAll('[data-scenario]')) b.onclick=()=>scenario(b.dataset.scenario)
for(const k of ['start','fail','duplicate','late']) $(k).onclick=()=>run(k)
const hints={
  card_declined:'Expect the agent to suggest another method and attach one payment link.',
  insufficient_funds:'Expect a different payment method suggestion with a link.',
  payment_timed_out:'Money may already be debited, so policy forces wait: no link, no double charge.',
  bank_technical_error:'Uncertain debit: the agent must wait, even if the model says otherwise.',
  payment_cancelled:'The customer backed out. Expect a gentle nudge with a retry link.'}
const explain=()=>{$('explain').textContent=hints[$('reason').value]}
$('reason').onchange=explain
explain()
$('fresh').onclick=()=>{current='';render()}
$('cases').onchange=e=>{current=e.target.value;render()}
render()
refresh()
setInterval(()=>{if(!document.hidden && !busy) refresh()},2500)
