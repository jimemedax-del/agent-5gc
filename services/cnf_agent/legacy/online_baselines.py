"""Explicit rule and single-turn LLM controls with the same safe tools/budgets."""
import re
from ..runtime.online_contracts import OnlineExtraction,OnlineReply
from ..runtime.compose_contracts import ComposeGoal
from ..runtime.schemas import Source
from ..runtime.live_requirements import user_clauses


class RuleProvider:
    def close(self):pass

    def extract_online(self,messages,max_tokens):
        message=messages[-1];text=message.text;goals=[]
        def source(quote):return Source(message_id=message.id,quote=quote)
        def matched(pattern,value):
            item=re.search(pattern,text,re.I)
            return (value(item),source(item[0])) if item else (None,None)
        scope=re.search('受控TCP下行组合实验',text)
        common={}
        for field,pattern,convert in (
            ('direction',r'TCP下行',lambda v:'downlink'),('protocol',r'TCP下行',lambda v:'TCP'),
            ('valid_for_seconds',r'实验(\d+)秒',lambda v:int(v[1])),
            ('measurement_window_seconds',r'测量窗口(\d+)秒',lambda v:int(v[1]))):
            common[field]=matched(pattern,convert)
        for slot,clause in user_clauses(text):
            values={'user_slot':slot};sources={'user_slot':source(re.search(r'UE\s*\d+',clause,re.I)[0])}
            fields=(('service_id',r'video-test|download-test',lambda v:v[0]),
                ('destination',r'边缘edge|中心core',lambda v:'edge' if 'edge' in v[0] else 'core'),
                ('min_bandwidth_mbps',r'最低带宽(\d+(?:\.\d+)?)\s*Mbps',lambda v:float(v[1])),
                ('max_bandwidth_mbps',r'上限(\d+(?:\.\d+)?)\s*Mbps',lambda v:float(v[1])),
                ('priority',r'普通优先级|高优先级|低优先级',lambda v:{'普通优先级':'normal','高优先级':'high','低优先级':'low'}[v[0]]))
            for field,pattern,convert in fields:
                item=re.search(pattern,clause)
                if item:values[field]=convert(item);sources[field]=source(item[0])
            for field,(value,where) in common.items():
                if where is not None:values[field]=value;sources[field]=where
            goals.append(ComposeGoal(**values,sources=sources))
        grant=re.search(r'本次测试允许后台下载业务配置上限从8\s*Mbps降低至2\s*Mbps',text)
        extraction=OnlineExtraction(scope='controlled_tcp_composition' if scope else None,
            scope_source=source(scope[0]) if scope else None,requests=tuple(goals),concession_source=source(grant[0]) if grant else None)
        return OnlineReply(extraction=extraction,tokens=0,metadata={'method':'frozen_explicit_rules'})


class SingleTurnProvider:
    """Independent extraction on each complete current message; no history."""
    def __init__(self,provider):self.provider=provider
    def extract_online(self,messages,max_tokens):return self.provider.extract_online((messages[-1],),max_tokens)
    def close(self):self.provider.close()
