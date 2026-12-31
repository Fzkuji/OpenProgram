from pathlib import Path
import subprocess
import pytest

from tests.support.transcript.history_wire import drawn_rows

ROOT = Path(__file__).resolve().parents[4]
WEB = ROOT / 'apps/web'
pytestmark = pytest.mark.browser


def test_steering_boundary_and_history(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = r'''
import React from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {MessageRow} from './components/chat/messages/list/rows/message-rows';
import {useSessionStore,selectRow} from './lib/session-store';
import {withCallStates} from './lib/chat/transcript/model/turn-rows';
import {publishedTurn} from './tests/_support/published-turn.mjs';
window.fetch=async()=>new Response('{}',{headers:{'content-type':'application/json'}});
const sid='steer-test',uid='turn',rid='turn_reply';
useSessionStore.setState({currentSessionId:sid,activeChatKey:sid});
const turn=publishedTurn(sid,{id:uid,role:'user',rowKind:'user',content:'go',status:'done'});
turn.startReply();
window.turn=turn;
window.delta=text=>turn.event({type:'text',text});
window.steer=(id,text,timestamp)=>turn.event({type:'steer',id,text,timestamp});
// The opening user row is not part of what this test reads.
function App(){const ids=useSessionStore(s=>s.messageOrder[sid]);return <>{ids?.filter(id=>id!==uid).map(id=><MessageRow key={id} id={id} sessionIdOverride={sid}/>)}</>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient()}><App/></QueryClientProvider>);
window.reply=()=>{const reply=selectRow(sid,rid)(useSessionStore.getState());return {content:reply.content,blocks:reply.blocks};};
// A read: the rows the server sends for what was stored.
window.applyDrawn=rows=>useSessionStore.getState().applyRead(sid,rows.map(withCallStates));
'''
    bundle=tmp_path/'steer.js'
    subprocess.run(['node','-e',"require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'css'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",str(WEB),str(bundle),entry],cwd=ROOT,check=True,capture_output=True)
    with sync_playwright() as runtime:
        browser=runtime.chromium.launch()
        try:
            page=browser.new_page(viewport={'width':760,'height':700})
            errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('http://steer.test/**',lambda r:r.fulfill(body='<!doctype html><div id="root"></div>',content_type='text/html; charset=utf-8'))
            page.goto('http://steer.test/')
            if bundle.with_suffix('.css').exists():page.add_style_tag(path=str(bundle.with_suffix('.css')))
            for sheet in ['design/controls.css','design/motion.css','design/type.css','base/document.css','base/focus.css','base/list-row.css','base/layout.css','base/scrollbar.css','base/sidebar.css','base/desktop-chrome.css','base/motion.css','base/canvas-drag.css','chat/messages/bubbles.css','chat/messages/stream-blocks.css','chat/messages/message-actions.css']:
                page.add_style_tag(path=str(WEB/'app/styles'/sheet))
            page.add_script_tag(path=str(bundle))
            # Text streams by offset; each steer is published as its own row and a block of the reply.
            page.evaluate("delta('BEFORE INPUT'); steer('steer-1','FIRST INPUT',123)")
            page.evaluate("delta('AFTER FIRST')")
            expect(page.locator('#root')).to_contain_text('AFTER FIRST')
            page.evaluate("steer('steer-2','SECOND INPUT',124)")
            page.evaluate("delta('AFTER SECOND'); turn.publishReply()")
            expect(page.locator('#root')).to_contain_text('AFTER SECOND')
            def spoken():
                # What was said, without the time and buttons a bubble holds beside it.
                return [s.strip() for s in page.locator('.chat-text, .message.user .user-md').all_text_contents()]
            def order():
                assert spoken()==['BEFORE INPUT','FIRST INPUT','AFTER FIRST','SECOND INPUT','AFTER SECOND']
                expect(page.locator('[data-msg-id="steer-1"]')).to_have_count(1)
                expect(page.locator('[data-msg-id="steer-2"]')).to_have_count(1)
            order()
            # A row published again neither duplicates nor moves an input.
            page.evaluate("turn.putRow({id:'steer-1',role:'user',rowKind:'user',content:'FIRST INPUT',status:'done',steering:true,steeringReplyId:'turn_reply',timestamp:123},'turn')")
            order()
            page.evaluate("turn.frame({type:'cancelled'}); turn.publishReply({status:'cancelled'})")
            order()
            reply=page.evaluate('reply()')
            page.evaluate('rows=>applyDrawn(rows)',drawn_rows([
                {'id':'turn_reply','role':'assistant','content':reply['content'],'blocks':reply['blocks'],'status':'completed','predecessor':'steer-2'},
                {'id':'steer-1','role':'user','content':'FIRST INPUT','steering':True,'predecessor':'turn','origin':'person'},
                {'id':'steer-2','role':'user','content':'SECOND INPUT','steering':True,'predecessor':'steer-1','origin':'person'},
            ]));order()
            # Each message shows its own action row, below its bubble: hovering the
            # reply around it or another message in that reply shows none of it.
            shown="""async()=>{await Promise.all(document.getAnimations().map(a=>a.finished.catch(()=>{})));
                return [...document.querySelectorAll('.message.user')].filter(m=>getComputedStyle(m.querySelector('.user-msg-actions')).opacity==='1').map(m=>m.dataset.msgId)}"""
            page.get_by_text('AFTER FIRST').hover()
            assert page.evaluate(shown)==[]
            for steer in ('steer-1','steer-2'):
                page.locator(f'[data-msg-id="{steer}"] .message-content').hover()
                page.wait_for_function("id=>getComputedStyle(document.querySelector(`[data-msg-id=\"${id}\"] .user-msg-actions`)).opacity==='1'",arg=steer)
                assert page.evaluate(shown)==[steer]
                bubble=page.locator(f'[data-msg-id="{steer}"] .message-content').bounding_box()
                row=page.locator(f'[data-msg-id="{steer}"] .user-msg-actions').bounding_box()
                assert row['y']>=bubble['y']+bubble['height'],(bubble,row)
                below=page.get_by_text('AFTER FIRST' if steer=='steer-1' else 'AFTER SECOND').bounding_box()
                assert row['y']+row['height']<=below['y']+1,(row,below)
            page.mouse.move(0,0)
            page.set_viewport_size({'width':390,'height':700})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(tmp_path/'steer.png'))
            page.evaluate('rows=>applyDrawn(rows)',drawn_rows([
                {'id':'oldreply','role':'assistant','content':'OLD ANSWER','predecessor':'oldsteer'},
                {'id':'oldsteer','role':'user','content':'OLD INPUT','steering':True,'predecessor':'olduser','origin':'person'},
            ]))
            expect(page.locator('#root')).to_contain_text('OLD ANSWER')
            assert spoken()==['OLD INPUT','OLD ANSWER']
            assert not errors,errors
        finally:browser.close()
