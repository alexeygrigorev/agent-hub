// Real public five-DO replay of a genuine qualified exit that arrives after the no-native reaper
// failed the attempt (intake 2d29fe1a). Native receipts are explicitly synthetic.
import assert from 'node:assert/strict';
export async function lateReapedExit({api,expect,fixture,socket,intake,start,project,machine,hostToken}){
 const task=expect((await intake('late-reaped-exit')).response,201,'late exit task').intake,connection=await socket(hostToken);
 try{
  const session=expect(await start(task.id,'late-reaped-start'),201,'late exit start').session;
  const offer=(await connection.wait(v=>v.type==='session.offer'&&v.offer.session_id===session.id)).offer;
  connection.socket.send(JSON.stringify({type:'offer_ack',session_id:session.id,epoch:offer.epoch}));await connection.wait(v=>v.type==='ack'&&v.session_id===session.id);
  const admission=expect(await api('/api/sessions/'+session.id+'/admission','POST',{operation_id:offer.operation_id,epoch:offer.epoch},hostToken),200,'admitted before any native identity');
  // The host never reports a native id in time: the real reaper fails the attempt.
  const reaped=expect(await fixture('machine',machine,'reap-claimed',{id:session.id,machine_id:machine,age_ms:10*60_000}),200,'real no-native reaper');
  assert.equal(reaped.reaped,1,'reaper must fail exactly the aged claimed launch');
  for(let i=0;i<200;i++){if((expect(await api('/api/intakes/'+task.id),200,'reaped task').intake.status)==='failed')break;await new Promise(r=>setTimeout(r,10));}
  const failed=expect(await api('/api/intakes/'+task.id),200,'reaped task').intake;assert.equal(failed.status,'failed');
  const native='99999999-3333-4333-8444-000000000001',evidence={source:'aplexer_retirement',fixture:true,native_identity:{id:native,tag:'task-hub2-'+session.id,workspace:offer.launch.workspace},containment_empty:true,native_deadline:{deadline_ms:admission.runtime_deadline,exceeded:false},native_exit:{code:0,exited_at_ms:admission.observed_at+1}};
  const path='/api/sessions/'+session.id+'/finish',body={operation_id:offer.operation_id,epoch:offer.epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence};
  // Stale identity and unqualified proof stay refused.
  for(const[changed,label]of[[{...body,operation_id:'foreign-op'},'wrong operation'],[{...body,epoch:offer.epoch+1},'wrong epoch'],[{...body,evidence:{...evidence,containment_empty:false}},'containment not empty'],[{...body,evidence:{...evidence,native_identity:{...evidence.native_identity,workspace:'/foreign'}}},'foreign workspace']])expect(await api(path,'POST',changed,hostToken),409,label);
  const late=await api(path,'POST',body,hostToken);assert([200,201,202].includes(late.status),'genuine late exit must not be finish_conflict: '+JSON.stringify(late));
  await fixture('machine',machine,'due-outbox',{id:'finish:'+offer.operation_id});
  const after=expect(await api('/api/intakes/'+task.id),200,'task after late exit').intake;
  assert.equal(after.status,'failed','a clean late exit never becomes a completion');
  assert.equal(after.final_evidence.exit_code,0);assert.equal(after.final_evidence.native_exit_confirmed,true);assert.equal(after.final_evidence.reason,failed.final_evidence?.reason);
  const history=expect(await api('/api/intakes/'+task.id+'/history'),200,'late exit history');assert.equal(history.events.filter(e=>e.kind==='native_session_started').length,0);
  expect(await api(path,'POST',body,hostToken),200,'exact replay is a duplicate');
  expect(await api(path,'POST',{...body,launch_failed:true},hostToken),409,'late exit is not replayable as an abort');
  expect(await api(path,'POST',{...body,exit_code:1,evidence:{...evidence,native_exit:{code:1,exited_at_ms:admission.observed_at+1}}},hostToken),409,'changed evidence conflicts');
  return{reaped_then_late_exit_recorded:true,outcome_kept_failed:true,stale_and_unqualified_refused:true,exact_replay_duplicate:true};
 }finally{connection.socket.close();}
}
