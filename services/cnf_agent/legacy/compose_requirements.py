"""Validate source ownership and limited TCP goals before any network tool."""
import re
from ..runtime.live_requirements import belongs_to_user,bound_matches,time_matches,common_or_owned,TIME_ROLES
from ..runtime.readonly import numeric_sources_valid


def assess(requirement,messages,*,online=False):
    texts={m.id:m.text for m in messages}
    sources=[s for r in requirement.requests for s in r.sources.values()]+list(requirement.unsupported_goals)
    if requirement.scope_source:sources.append(requirement.scope_source)
    if any(s.message_id not in texts or s.quote not in texts[s.message_id] for s in sources):
        return 'rejected',('字段来源不属于用户原话',)
    if requirement.unsupported_goals:return 'rejected',('包含组合工具不支持的目标',)
    if requirement.ambiguities:return 'clarify',requirement.ambiguities
    if requirement.scope is None or requirement.scope_source is None or not re.search('受控.*组合|组合.*实验',requirement.scope_source.quote):
        return 'clarify',('请明确受控 TCP 下行组合实验',)
    if len(requirement.requests)!=2:return 'clarify',('需要两名 UE 的独立业务目标',)
    if {r.user_slot for r in requirement.requests}!={'ue1','ue2'}:return 'rejected',('只支持 UE1、UE2',)
    if {r.service_id for r in requirement.requests}!={'video-test','download-test'}:return 'clarify',('需要明确视频测试与下载测试各自所属的 UE',)
    for r in requirement.requests:
        required=('direction','protocol','destination','max_bandwidth_mbps','priority','valid_for_seconds','measurement_window_seconds')
        if online:required+=('min_bandwidth_mbps',)
        if any(getattr(r,k) is None for k in required):return 'clarify',('请补齐目的地、方向、协议、限速、优先级和实验窗口',)
        if r.direction!='downlink' or r.protocol!='TCP':return 'rejected',('仅支持 TCP 下行',)
        if r.valid_for_seconds!=(150 if online else 30) or r.measurement_window_seconds!=20:return 'rejected',('实验时长或窗口不受支持',)
        if (not online and r.min_bandwidth_mbps is not None) or r.max_latency_ms is not None or r.max_loss_percent is not None:
            return 'rejected',('F3b 尚不接受保底、时延或丢包目标',)
        if not online and r.priority!='normal':return 'rejected',('共享优先级需后续专项验收，F3b 仅同等优先',)
        if not numeric_sources_valid(r) or not bound_matches(r.sources['max_bandwidth_mbps'].quote,r.max_bandwidth_mbps,False):
            return 'clarify',('上限数值、单位和语义来源不足',)
        if online and not bound_matches(r.sources['min_bandwidth_mbps'].quote,r.min_bandwidth_mbps,True):return 'clarify',('最低目标来源不足',)
        owned=('user_slot','service_id','destination','max_bandwidth_mbps','priority')+(('min_bandwidth_mbps',) if online else ())
        if not all(belongs_to_user(r.sources[k],r.user_slot,texts) for k in owned):
            return 'clarify',('用户、业务、后端或限速来源归属不清',)
        patterns={'service_id':r'视频|video-test' if r.service_id=='video-test' else r'下载|download-test',
                  'destination':r'中心|core' if r.destination=='core' else r'边缘|edge',
                  'priority':{'normal':r'普通|同等|公平|正常','high':r'高|优先','low':r'低'}[r.priority],
                  'direction':r'下行|下载|downlink','protocol':r'TCP'}
        if not all(re.search(pattern,r.sources[k].quote,re.I) for k,pattern in patterns.items()):
            return 'clarify',('业务、目的地、方向、协议或优先级引用不一致',)
        if not all(time_matches(r.sources[k].quote,getattr(r,k),k) for k in TIME_ROLES):
            return 'clarify',('实验时长与测量窗口角色不一致',)
        if not all(common_or_owned(r.sources[k],r.user_slot,texts,pattern) for k,pattern in dict(TIME_ROLES,direction=r'上行|下行|上传方向|下载方向|uplink|downlink',protocol=r'UDP|TCP').items()):
            return 'clarify',('共同设置不能覆盖另一 UE 的专属目标',)
    return 'ready',()
