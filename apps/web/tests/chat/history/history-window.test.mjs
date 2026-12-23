import assert from 'node:assert/strict';
import test from 'node:test';
import {HistoryWindow,HISTORY_WINDOW_PAGES,HISTORY_WINDOW_BYTES,HISTORY_PAGE_TURNS,HISTORY_PAGE_BYTES} from '../../../lib/chat/transcript/model/history-window.ts';
const total=300000;
const turnsFrom=(start,size=25,text='content')=>{
 const end=Math.min(total,start+size);
 return {turns:Array.from({length:end-start},(_,i)=>({id:`t${start+i}`,rows:[{id:`t${start+i}`,content:text}]})),
  window:{head_id:'head',revision:7,start,end,total,before:start?`t${start}`:null,after:end<total?`t${end-1}`:null}};
};
const place=(w,p,d,anchor)=>w.addTurns(p.turns,p.window,d,anchor);
test('300000 one-row turns traverse both directions with bounded data and exact cursors',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(total-25),'latest');
 for(let start=total-50;start>=0;start-=25){
  assert.equal(place(window,turnsFrom(start),'older'),true);
  assert.ok(window.pageCount<=HISTORY_WINDOW_PAGES);assert.equal(window.history.start,start);assert.ok(window.rowIds.length<=150);
 }
 assert.equal(window.history.before,null);
 for(let start=window.history.end;start<total;start+=25)assert.equal(place(window,turnsFrom(start),'newer'),true);
 assert.equal(window.history.end,total);assert.equal(window.history.after,null);
});
test('a page is placed by position and one that touches nothing held is dropped',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(100),'latest');
 assert.equal(place(window,turnsFrom(500),'newer'),false);assert.deepEqual([window.history.start,window.history.end],[100,125]);
 assert.equal(place(window,turnsFrom(75),'older'),true);assert.deepEqual([window.history.start,window.history.end],[75,125]);
 assert.equal(window.rowIds[0],'t75');assert.equal(window.rowIds.at(-1),'t124');
});
test('an overlapping page adds only the turns not held',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(100),'latest');place(window,turnsFrom(90),'older');
 assert.equal(window.rowIds.length,35);assert.equal(new Set(window.rowIds).size,35);assert.equal(window.history.start,90);
});
test('a page reply never moves the revision; replacing the window sets it',()=>{
 const window=new HistoryWindow();const first=turnsFrom(100);first.window.revision=3;place(window,first,'latest');
 const older=turnsFrom(75);older.window.revision=9;place(window,older,'older');assert.equal(window.history.revision,3);
 const replaced=turnsFrom(500);replaced.window.revision=11;place(window,replaced,'around');assert.equal(window.history.revision,11);assert.equal(window.pageCount,1);
});
test('eviction drops whole pages of turns and keeps the reader anchor',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(0),'latest');
 for(let start=25;start<=25*HISTORY_WINDOW_PAGES;start+=25)place(window,turnsFrom(start),'newer','t0');
 assert.equal(window.history.start,0);assert.equal(window.pageCount,HISTORY_WINDOW_PAGES);assert.ok(window.rowIds.includes('t0'));
});
test('byte eviction keeps indivisible oversized turns readable',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(0,1,'中'.repeat(1000000)),'latest');
 for(let start=1;start<4;start++)place(window,turnsFrom(start,1,'中'.repeat(1000000)),'newer');
 assert.ok(window.bytes<=HISTORY_WINDOW_BYTES);assert.equal(window.pageCount,2);
 place(window,turnsFrom(4,1,'x'.repeat(HISTORY_WINDOW_BYTES+1)),'newer');
 assert.equal(window.pageCount,1);assert.equal(window.rowIds[0],'t4');
});
test('a whole read of the newest page keeps the older turns held before it',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(total-25),'latest');place(window,turnsFrom(total-50),'older');
 const fresh=turnsFrom(total-25);fresh.window.revision=12;
 assert.equal(window.renewLatest(fresh.turns,fresh.window),true);
 assert.equal(window.history.start,total-50);assert.equal(window.history.before,`t${total-50}`);
 assert.equal(window.history.revision,12);assert.equal(window.rowIds.length,50);assert.equal(new Set(window.rowIds).size,50);
});
test('a newest page that starts inside a held page keeps only that page\'s older turns',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(total-25),'latest');place(window,turnsFrom(total-50),'older');
 const fresh=turnsFrom(total-30,30);
 assert.equal(window.renewLatest(fresh.turns,fresh.window),true);
 assert.equal(window.history.start,total-50);assert.equal(window.rowIds.length,50);
 assert.equal(window.rowIds[19],`t${total-31}`);assert.equal(window.rowIds[20],`t${total-30}`);
});
test('a newest page of another branch, or one with nothing older held, does not renew',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(total-25),'latest');place(window,turnsFrom(total-50),'older');
 const other=turnsFrom(total-25);other.turns=other.turns.map(t=>({...t,id:`b${t.id}`}));
 assert.equal(window.renewLatest(other.turns,other.window),false);assert.equal(window.history.start,total-50);
 const all=turnsFrom(total-60,60);assert.equal(window.renewLatest(all.turns,all.window),false);
});
const live=(n,text='content')=>({id:`t${n}`,rows:[{id:`t${n}`,content:text}]});
/** A conversation open at its newest page, then `count` turns arriving one by one. */
const grown=(count,anchor)=>{
 const window=new HistoryWindow(),first=turnsFrom(0,10);first.window.total=10;first.window.after=null;place(window,first,'latest');
 let most=0;
 for(let n=10;n<10+count;n++){window.noteTurns([live(n)]);if(window.isOver)window.evict('newer',anchor?[anchor]:[]);most=Math.max(most,window.rowIds.length);}
 return {window,most};
};
test('turns that arrive live fill the window to the limit a read fills it to, however many come',()=>{
 for(const count of [300,3000,30000]){
  const {window,most}=grown(count);
  assert.ok(window.pageCount<=HISTORY_WINDOW_PAGES);assert.ok(most<=HISTORY_WINDOW_PAGES*HISTORY_PAGE_TURNS+1,`${most} turns`);
  assert.equal(window.history.end,10+count);assert.equal(window.history.total,10+count);assert.equal(window.history.after,null);
  assert.equal(window.history.before,window.rowIds[0]);assert.equal(window.history.start,10+count-window.rowIds.length);
 }
});
test('a reader in history keeps their page; the newest turns go, and come back by their cursor',()=>{
 const {window}=grown(400,'t3');
 assert.equal(window.history.start,0);assert.ok(window.holdsTurn('t3'));assert.ok(window.pageCount<=HISTORY_WINDOW_PAGES);
 assert.equal(window.history.after,`t${window.history.end-1}`);assert.ok(window.history.end<410);
});
test('turns past the window only count',()=>{
 const window=new HistoryWindow();place(window,turnsFrom(100),'around');const held=window.rowIds.length;
 window.noteTurns([],3);assert.equal(window.history.total,total+3);assert.equal(window.rowIds.length,held);assert.equal(window.history.after,'t124');
});
test('what a held reply grows by counts towards the byte limit, and its last write sets its size',()=>{
 const window=new HistoryWindow();const first=turnsFrom(0,2);first.window.total=2;place(window,first,'latest');
 const before=window.bytes,item={id:'b',type:'text',text:'x'.repeat(1000)};
 window.noteSizes([{kind:'item_upsert',turnId:'t1',rowId:'t1',list:'blocks',item,index:0}]);
 assert.equal(window.bytes,before+JSON.stringify(item).length);
 window.noteRows([{turnId:'t1',afterRowId:'t1',rowId:'reply'}]);
 const row={id:'reply',content:'y'.repeat(5000)};
 window.noteSizes([{kind:'row_upsert',turnId:'t1',afterRowId:'t1',row},{kind:'row_upsert',turnId:'t1',afterRowId:'t1',row}]);
 assert.equal(window.bytes,before+JSON.stringify(item).length+JSON.stringify(row).length);
 assert.deepEqual(window.rowIds,['t0','t1','reply']);
});
test('live turns of great size start new pages by their bytes',()=>{
 const window=new HistoryWindow();const first=turnsFrom(0,1);first.window.total=1;place(window,first,'latest');
 for(let n=1;n<40;n++){window.noteTurns([live(n,'x'.repeat(HISTORY_PAGE_BYTES))]);window.evict('newer');}
 assert.ok(window.bytes<=HISTORY_WINDOW_BYTES);assert.equal(window.history.end,40);assert.ok(window.rowIds.length<=HISTORY_WINDOW_PAGES+1);
});
