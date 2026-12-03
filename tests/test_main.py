from datetime import datetime,timezone
from decimal import Decimal as D
import main
import engine
import store
import credentials
import discovery
import venue


def test_one_cycle_confirms_saved_attempt_even_when_discovery_fails(tmp_path,monkeypatch):
    path=tmp_path/'bot.sqlite';conn=store.connect(path)
    trade=engine.Trade('a',budget=D('2'),order_id='o',phase='pending',price_bound=D('.4'),sl_price=D('.2'),tp_price=D('.6'))
    store.save_attempt(conn,trade);conn.close()
    monkeypatch.setattr(credentials,'authenticated_client',lambda:object())
    from copytrade.tracker import CopyTradeTracker  # no real leaderboard/lease/RPC from a unit test
    monkeypatch.setattr(CopyTradeTracker,'refresh_whales',lambda self,*a,**k:False)
    monkeypatch.setattr(CopyTradeTracker,'start_detector',lambda self,*a,**k:None)
    monkeypatch.setattr(discovery,'discover',lambda *a,**k:(_ for _ in ()).throw(OSError('offline')))
    monkeypatch.setattr(venue,'attempt_result',lambda c,o,ids:dict(terminal=True,trades=[dict(trade_id='f',order_id=o,token_id='a',side='BUY',status='CONFIRMED',shares='2',execution_price='.39',executed_at=datetime(2026,10,1,tzinfo=timezone.utc))]))
    assert main.main(['--amount-per-buy','2','--weekly-loss-limit','10','--database',str(path),'--execute','--once'])==0
    conn=store.connect(path)
    assert store.load_attempts(conn)==[]


def test_capital_split_parameters_reach_the_engine_state(tmp_path,monkeypatch,capsys):
    import json
    cfg=json.loads(open('config/strategy.json').read())
    cfg['copy_trading']['allocation_pct']=0.7;cfg['router']['allocation_pct']=0.5  # over 100%: router capped
    cfg_path=tmp_path/'cfg.json';cfg_path.write_text(json.dumps(cfg))
    path=tmp_path/'bot.sqlite'
    monkeypatch.setattr(credentials,'authenticated_client',lambda:object())
    from copytrade.tracker import CopyTradeTracker
    monkeypatch.setattr(CopyTradeTracker,'refresh_whales',lambda self,*a,**k:False)
    monkeypatch.setattr(CopyTradeTracker,'start_detector',lambda self,*a,**k:None)
    monkeypatch.setattr(discovery,'discover',lambda *a,**k:(_ for _ in ()).throw(OSError('offline')))
    assert main.main(['--config',str(cfg_path),'--database',str(path),'--execute','--once'])==0
    conn=store.connect(path)
    assert store.get_state(conn,'copy_trading_allocation_pct')=='0.7'
    assert abs(float(store.get_state(conn,'router_allocation_pct'))-0.3)<1e-9
    out=capsys.readouterr().out
    assert 'router capped at 30%' in out and 'copy trading 70% / router 30%' in out


def test_capital_split_80_20_has_no_float_cap_warning(tmp_path,monkeypatch,capsys):
    import json
    cfg=json.loads(open('config/strategy.json').read())
    cfg['copy_trading']['allocation_pct']=0.8;cfg['router']['allocation_pct']=0.2
    cfg_path=tmp_path/'cfg.json';cfg_path.write_text(json.dumps(cfg))
    monkeypatch.setattr(credentials,'authenticated_client',lambda:object())
    from copytrade.tracker import CopyTradeTracker
    monkeypatch.setattr(CopyTradeTracker,'refresh_whales',lambda self,*a,**k:False)
    monkeypatch.setattr(CopyTradeTracker,'start_detector',lambda self,*a,**k:None)
    monkeypatch.setattr(discovery,'discover',lambda *a,**k:(_ for _ in ()).throw(OSError('offline')))
    assert main.main(['--config',str(cfg_path),'--database',str(tmp_path/'b.sqlite'),'--execute','--once'])==0
    out=capsys.readouterr().out
    assert 'capped' not in out and 'copy trading 80% / router 20%' in out
    assert store.get_state(store.connect(tmp_path/'b.sqlite'),'router_allocation_pct')=='0.2'


def test_live_and_shadow_share_one_capital_split():
    import json
    cfg=json.loads(open('config/strategy.json').read())
    assert cfg['copy_trading']['allocation_pct']==1.0 and cfg['router']['allocation_pct']==0.0
    assert not any('shadow_allocation_pct' in cfg[b] for b in ('copy_trading','router'))


def test_capital_split_100_copy_gives_router_zero(tmp_path,monkeypatch,capsys):
    import json
    cfg=json.loads(open('config/strategy.json').read())
    cfg['copy_trading']['allocation_pct']=1.0;cfg['router']['allocation_pct']=0.0
    cfg_path=tmp_path/'cfg.json';cfg_path.write_text(json.dumps(cfg))
    monkeypatch.setattr(credentials,'authenticated_client',lambda:object())
    from copytrade.tracker import CopyTradeTracker
    monkeypatch.setattr(CopyTradeTracker,'refresh_whales',lambda self,*a,**k:False)
    monkeypatch.setattr(CopyTradeTracker,'start_detector',lambda self,*a,**k:None)
    monkeypatch.setattr(discovery,'discover',lambda *a,**k:(_ for _ in ()).throw(OSError('offline')))
    assert main.main(['--config',str(cfg_path),'--database',str(tmp_path/'c.sqlite'),'--execute','--once'])==0
    out=capsys.readouterr().out
    assert 'capped' not in out and 'copy trading 100% / router 0%' in out
    conn=store.connect(tmp_path/'c.sqlite')
    assert store.get_state(conn,'copy_trading_allocation_pct')=='1.0'
    assert store.get_state(conn,'router_allocation_pct')=='0.0'


def test_slow_tick_report_names_phases_only_past_threshold():
    from main import slow_tick_report
    marks = [('recovery', 110.0), ('discovery', 130.0), ('screen+trade', 500.0)]
    assert slow_tick_report(100.0, marks, 600) == ''
    assert slow_tick_report(100.0, marks, 0) == ''          # 0 disables the warning
    assert slow_tick_report(100.0, [], 1) == ''
    line = slow_tick_report(100.0, marks, 300)
    assert line == '[Tick] slow cycle: 400s (recovery 10s, discovery 20s, screen+trade 370s)'
