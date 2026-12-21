const $ = id => document.getElementById(id)
let current = '', rows = [], checkout = false, busy = false, version = '', sequence = 0
function add(parent, tag, text, cls=''){
  const node = document.createElement(tag)
  node.textContent = text
  node.className = cls
  parent.append(node)
  return node
}
const selected = () => rows.find(r => r.id === current)
function render(){
  const c = selected()
  const sim = c?.simulated
  $('start').disabled = busy || !checkout
  $('hint').textContent = checkout ? '' : 'Simulation only'
  $('duplicate').disabled = busy || !sim || !c.last
  $('late').disabled = busy || (sim && (c.paid || c.attempts >= 2))
  $('fail').disabled = busy
  $('status').textContent = !c ? 'Ready' : c.paid ? 'Recovered' : c.attempts ? c.attempts+'/2 attempts' : 'Awaiting webhook'
  $('status').classList.toggle('paid', !!c?.paid)
  const list = $('cases')
  list.replaceChildren(new Option('New simulation',''))
  for(const r of rows) list.add(new Option((r.simulated?'Simulation · '+r.id.slice(-8):r.id)+(r.paid?' · Paid':''),r.id))
  list.value = current
  const log = $('timeline'), chat = $('messages')
  log.replaceChildren()
  chat.replaceChildren()
  if(!c) add(log,'div','Start a test checkout or simulate a failed payment to see agent decisions.','empty')
  for(const [stamp,line] of c?.timeline || []){
    const entry = add(log,'div','',/^(LLM|Rule fallback)/.test(line)?'event decision':'event')
    add(entry,'time',new Date(stamp).toLocaleTimeString())
    add(entry,'div',line)
  }
  if(!c?.messages.length) add(chat,'div',c?.paid?'Recovered before outreach. No message sent.':'Recovery messages will appear here.','empty')
  for(const msg of c?.messages || []){
    const bubble = add(chat,'div','','bubble')
    add(bubble,'b','RecoverAI')
    add(bubble,'div',msg.text)
    if(!msg.attach || !c.url || c.paid) continue
    if(sim) add(bubble,'button','Simulate link payment · ₹1,499').onclick = ()=>run('pay')
    else if(c.url.startsWith('https://')){
      const link = add(bubble,'a','Open test payment link ↗')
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
    $('connection').textContent='Reconnecting'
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
async function run(action){
  if(busy) return
  busy=true
  $('notice').textContent=''
  render()
  try{
    const oid=selected()?.simulated ? '?oid='+encodeURIComponent(current) : ''
    const reason=['fail','late'].includes(action)?(oid?'&':'?')+'reason='+$('reason').value:''
    const data=await request(action==='start'?'start':'sim/'+action+oid+reason,'POST')
    current=data.id
    await refresh()
    if(action==='start') await openCheckout(data)
  }catch(e){$('notice').textContent=e.message}
  finally{busy=false;render()}
}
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
