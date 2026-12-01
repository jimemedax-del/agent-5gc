"""Human summaries and portable JSONL exports from canonical SQLite events."""
import json
from pathlib import Path

from ..runtime.schemas import Session


LABELS = {
    'waiting_input': '等待补充需求', 'succeeded': '模拟任务通过', 'rejected': '请求被拒绝',
    'failed': '任务失败', 'result_unknown': '操作结果不明', 'restore_failed': '恢复失败',
    'budget_exceeded': '预算耗尽',
    'read_only_complete': '真实模型只读分析完成',
}


def summary(session: Session) -> str:
    modes = {'simulated': '模拟 F1：无真实模型/网络操作',
             'real_model_readonly': 'F2 真实模型，只读；未下发网络配置',
             'real_model_live': 'F3a 真实模型与受控实网实验',
             'real_model_compose':'F3b 真实模型与受控 TCP 组合',
             'real_model_online':'F4 真实模型与同会话在线调整',
             'real_model_feedback':'F5 测量驱动的有限反馈',
             'real_model_functional_preview':'R3 真实模型功能方案草案；未下发配置'}
    mode = modes[session.mode]
    label = '受控实网实验通过' if session.mode in ('real_model_live','real_model_compose','real_model_online','real_model_feedback') and session.phase.value == 'succeeded' else LABELS.get(session.phase.value, session.phase.value)
    lines = [f'[{mode}] 会话 {session.id}',
             f'状态：{label}；需求版本 {session.requirement_version}']
    lines.extend(session.notes)
    if session.mode == 'real_model_readonly' and session.requirement:
        lines.append('需求：' + json.dumps(session.requirement.model_dump(
            exclude={'version', 'sources'}, exclude_none=True), ensure_ascii=False))
    if session.read_facts:
        lines.append('观测来源：' + session.read_facts.mode)
    if session.interpretation:
        lines.append(session.interpretation.summary)
        lines.extend(session.interpretation.limitations)
    if session.plan:
        if session.mode == 'real_model_functional_preview':
            lines.append('功能方案校验：' + session.plan.status + '；可执行=False')
            if session.observation:
                lines.append('观测来源：' + session.observation.mode)
            for chain in session.requirement.chains:
                lines.append(chain.service_id + '：' + ' → '.join(f.function_id + '@' + f.node for f in chain.functions))
            if session.deployment_preview is not None:
                lines.append('逻辑实例预览：' + str(sum(len(s.instances) for s in session.deployment_preview.services))
                             + ' 项；创建/复用待定，未生成可下发 YAML')
        elif session.mode in ('real_model_compose','real_model_online','real_model_feedback'):
            if session.mode=='real_model_online':lines.append('初始方案：')
            lines.extend(f"{r['user_slot']} / {r['service_id']} → {r['destination']}；配置上限 {r['max_mbps']} Mbps" for r in session.plan.document['requests'])
            if session.mode=='real_model_online' and session.update_plan:
                lines.append('变更方案：')
                lines.extend(f"{r['user_slot']} / {r['service_id']} → {r['destination']}；窗口目标至少 {r['min_mbps']} Mbps、上限 {r['max_mbps']} Mbps" for r in session.update_plan.document['requests'])
        elif session.mode == 'real_model_live':
            lines.append('E3 策略：' + session.plan.selected_mode)
        else:
            lines.append('模拟方案：' + ', '.join(action.kind for action in session.plan.actions))
    if session.mode=='real_model_feedback' and session.diagnosis:
        lines.append('反馈判断：'+session.diagnosis.action+' / '+session.diagnosis.reason)
        lines.append(session.diagnosis.explanation)
    if session.operation_id:
        lines.append('操作编号：' + session.operation_id)
    if session.result:
        lines.append(f'结果：{session.result.outcome}；恢复：{session.result.restoration}')
        if session.result.mode == 'live':
            lines.extend(f'{check.name}：实收 {check.actual}，目标 {check.expected}，通过={check.passed}' for check in session.result.checks)
            lines.append('实网证据：' + str(session.result.evidence))
    lines.append('累计用量：' + session.usage.model_dump_json())
    return '\n'.join(lines)


def export_events(events: list[dict], path: str | Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        for event in events:
            stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')
