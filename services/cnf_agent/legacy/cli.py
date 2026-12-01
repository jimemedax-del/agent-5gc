"""CLI for replay, readonly model analysis and controlled live transactions."""
import argparse
from pathlib import Path
import sys
import time

from pydantic import Field

from ..runtime.memory import ConcurrentUpdate, Memory
from ..runtime.provider import ReplayFrame, ReplayProvider
from ..runtime.schemas import Contract, Phase
from ..runtime.tools import Fault, SimulatedTools
from .trace import export_events, summary
from ..runtime.workflow import Workflow


class Scenario(Contract):
    frames: tuple[ReplayFrame, ...] = Field(min_length=1)
    fault: Fault = 'none'
    expected_phase: Phase


class ReplayFile(Contract):
    version: str
    mode: str
    scenarios: dict[str, Scenario]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='CNF Agent：F1 回放、F2 只读分析、F3a 受控实网实验')
    parser.add_argument('--db', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('demo', 'run'):
        command = commands.add_parser(name)
        command.add_argument('--replay', type=Path, required=True)
        command.add_argument('--scenario', required=True)
        if name == 'run':
            command.add_argument('--session')
            command.add_argument('--message')
    for name in ('show', 'export', 'schema'):
        command = commands.add_parser(name)
        if name != 'schema':
            command.add_argument('session')
        if name == 'export':
            command.add_argument('--output', type=Path, required=True)
        if name == 'schema':
            command.add_argument('--scope', choices=('replay', 'live','compose','online','feedback','functional',
                'functional-catalog','functional-observation','functional-preview'), default='replay')
    functional = commands.add_parser('functional', help='R3：真实模型生成四类功能方案草案与确定性校验；不部署')
    functional.add_argument('--config', type=Path)
    functional.add_argument('--session')
    functional.add_argument('--message', required=True)
    functional.add_argument('--observation-file', type=Path, help='显式离线夹具观测；不连接观测台或集群，不重写采样时间')
    functional.add_argument('--preview-output', type=Path, help='独占创建实例预览 JSON；仅合法草案产生预览')
    functional.add_argument('--max-output-tokens', type=int, help='本次功能方案的模型输出预算（256–8192），含推理 token')
    check = commands.add_parser('functional-check', help='离线校验保存的功能方案并生成实例预览；无需模型或集群')
    check.add_argument('--input', type=Path, required=True)
    check.add_argument('--output', type=Path)
    check.add_argument('--at', help='仅夹具回放可指定带时区的校验时间；不冒充现场新鲜度')
    chat = commands.add_parser('chat', help='DeepSeek 真实模型；仅只读查询，无配置执行')
    chat.add_argument('--config', type=Path)
    chat.add_argument('--session')
    chat.add_argument('--message', required=True)
    chat.add_argument('--facts-file', type=Path, help='显式使用标注为夹具的只读数据，不冒充现场')
    live = commands.add_parser('live', help='F3a：真实模型与一次 E3 受控下行实验；会写入并恢复专用队列')
    live.add_argument('--config', type=Path)
    live.add_argument('--session')
    live.add_argument('--message')
    live.add_argument('--wait', action='store_true', help='等待已有操作结果，最多 180 秒；超时不重放')
    compose=commands.add_parser('compose',help='F3b：真实模型与一次 TCP 组合配置、测量和恢复')
    compose.add_argument('--config',type=Path)
    compose.add_argument('--session')
    compose.add_argument('--message')
    compose.add_argument('--wait',action='store_true')
    online=commands.add_parser('online',help='F4：持续150秒TCP实验，一次有授权的在线带宽调整')
    online.add_argument('--config',type=Path)
    online.add_argument('--session')
    online.add_argument('--message')
    online.add_argument('--wait',action='store_true')
    feedback=commands.add_parser('feedback',help='F5：测量触发、目标不变、最多一次纠偏与复验')
    feedback.add_argument('--config',type=Path)
    feedback.add_argument('--session')
    feedback.add_argument('--message')
    feedback.add_argument('--wait',action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'run' and not args.session and args.message is None:
            raise ValueError('A new session requires --message; omit it only to continue an existing session')
        if args.command == 'schema':
            from ..runtime.schemas import Session
            import json
            if args.scope.startswith('functional'):
                from ..runtime.functional_contracts import (FunctionalProposal, FunctionCatalog,
                    FunctionalObservation, FunctionalDeploymentPreview)
                contract = {'functional': FunctionalProposal, 'functional-catalog': FunctionCatalog,
                    'functional-observation': FunctionalObservation,
                    'functional-preview': FunctionalDeploymentPreview}[args.scope]
                print(json.dumps(contract.model_json_schema(), ensure_ascii=False, indent=2))
            elif args.scope == 'live':
                from ..runtime.live_contracts import LiveSession
                print(json.dumps(LiveSession.model_json_schema(), ensure_ascii=False, indent=2))
            elif args.scope in ('compose','online','feedback'):
                from ..runtime.compose_contracts import ComposeSession
                from ..runtime.online_contracts import OnlineSession
                from ..runtime.feedback_contracts import FeedbackSession
                schema=FeedbackSession if args.scope=='feedback' else OnlineSession if args.scope=='online' else ComposeSession
                print(json.dumps(schema.model_json_schema(),ensure_ascii=False,indent=2))
            else:
                print(json.dumps(Session.model_json_schema(), ensure_ascii=False, indent=2))
            return 0
        if args.command == 'functional-check':
            return check_functional(args)
        default_db = {'chat': 'f2.sqlite', 'live': 'f3a.sqlite','compose':'f3b.sqlite','online':'f4.sqlite','feedback':'f5.sqlite','functional':'r3-functional.sqlite'}.get(args.command, 'f1.sqlite')
        db = args.db or Path('.work/cnf-agent') / default_db
        with Memory(db) as memory:
            if args.command in ('show', 'export'):
                session = memory.load(args.session)
                if args.command == 'export':
                    export_events(memory.events(session.id), args.output)
                print(summary(session))
                return 0
            if args.command == 'chat':
                return chat_readonly(args, memory)
            if args.command == 'functional':
                from ..runtime.deepseek import DeepSeekProvider, DeepSeekSettings
                from ..runtime.functional import FunctionalWorkflow, FunctionalFixtureReader
                default = Path('.work/cnf-agent/deepseek.local.json')
                path = args.config or (default if default.exists() else None)
                settings = DeepSeekSettings.load(path)
                if args.max_output_tokens is not None:
                    settings = DeepSeekSettings.model_validate({**settings.model_dump(),
                        'max_output_tokens': args.max_output_tokens})
                provider = DeepSeekProvider(settings)
                try:
                    reader = FunctionalFixtureReader(args.observation_file) if args.observation_file else None
                    workflow = FunctionalWorkflow(memory, provider, reader)
                    session = memory.load(args.session) if args.session else workflow.create()
                    if session.mode != 'real_model_functional_preview':
                        raise ValueError('Functional preview cannot continue a session from another workflow')
                    session = workflow.advance(session.id, args.message)
                    print(summary(session))
                    if args.preview_output and session.deployment_preview is not None:
                        args.preview_output.parent.mkdir(parents=True, exist_ok=True)
                        with args.preview_output.open('x', encoding='utf-8') as stream:
                            stream.write(session.deployment_preview.model_dump_json(indent=2) + '\n')
                    return 0 if session.phase in (Phase.READ_ONLY_COMPLETE, Phase.WAITING) else 1
                finally:
                    provider.close()
            if args.command in ('live','compose','online','feedback'):
                return live_experiment(args, memory)
            replay = ReplayFile.model_validate_json(args.replay.read_text(encoding='utf-8'))
            if replay.version != 'cnf-agent-replay-v1' or replay.mode != 'simulated':
                raise ValueError('Only F1 simulated replay files are accepted')
            scenario = replay.scenarios[args.scenario]
            workflow = Workflow(memory, ReplayProvider(scenario.frames), SimulatedTools(scenario.fault))
            session = memory.load(args.session) if args.command == 'run' and args.session else workflow.create()
            if session.mode != 'simulated':
                raise ValueError('F1 replay cannot continue an F2 session')
            messages = [frame.message for frame in scenario.frames] if args.command == 'demo' else [args.message]
            for message in messages:
                session = workflow.advance(session.id, message)
                print(summary(session))
                if session.phase != Phase.WAITING:
                    break
            if args.command == 'demo':
                return 0 if session.phase == scenario.expected_phase else 1
            return 0 if session.phase in (Phase.SUCCEEDED, Phase.WAITING) else 1
    except (ValueError, KeyError, OSError, ImportError, ConcurrentUpdate) as error:
        print(f'Agent 运行失败：{type(error).__name__}: {error}', file=sys.stderr)
        return 2


def check_functional(args):
    import json
    from datetime import datetime, timezone
    from ..runtime.functional import CATALOG, preview_proposal
    from ..runtime.functional_contracts import FunctionalCheckInput, FunctionCatalog

    value = FunctionalCheckInput.model_validate_json(args.input.read_text(encoding='utf-8-sig'))
    now = datetime.fromisoformat(args.at) if args.at else datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError('Validation time requires a timezone')
    if args.at and value.observation.mode != 'fixture':
        raise ValueError('A replay clock is only allowed for an explicit fixture')
    catalog = FunctionCatalog.model_validate_json(CATALOG.read_text(encoding='utf-8'))
    result, preview = preview_proposal(value.proposal, value.messages, catalog, value.observation, now)
    report = {'version': 'r3-functional-check-report-v1', 'mode': value.observation.mode,
              'checked_at': now.isoformat(), 'replay_clock': bool(args.at),
              'validation': result.model_dump(mode='json'),
              'deployment_preview': preview.model_dump(mode='json') if preview is not None else None}
    output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(output)
        print('功能方案校验：' + result.status + '；可执行=False；报告：' + str(args.output))
    else:
        print(output, end='')
    return 0 if result.status == 'valid_draft' else 1


def chat_readonly(args, memory):
    from ..runtime.deepseek import DeepSeekProvider, DeepSeekSettings
    from ..runtime.readonly import DashboardReader, FixtureReader, ReadOnlyWorkflow

    default_config = Path('.work/cnf-agent/deepseek.local.json')
    path = args.config if args.config is not None else (default_config if default_config.exists() else None)
    settings = DeepSeekSettings.load(path)
    provider = DeepSeekProvider(settings)
    try:
        reader = FixtureReader(args.facts_file) if args.facts_file else DashboardReader()
        workflow = ReadOnlyWorkflow(memory, provider, reader)
        session = memory.load(args.session) if args.session else workflow.create()
        if session.mode != 'real_model_readonly':
            raise ValueError('F2 cannot continue a replay session')
        session = workflow.advance(session.id, args.message)
        print(summary(session))
        return 0 if session.phase in (Phase.READ_ONLY_COMPLETE, Phase.WAITING) else 1
    finally:
        provider.close()


def live_experiment(args, memory):
    from ..runtime.deepseek import DeepSeekProvider, DeepSeekSettings
    from .live_tools import LiveTools
    from .live_transport import SshTransport
    from .live_workflow import LiveWorkflow

    workflow_class,tools_class,transport_class,mode=LiveWorkflow,LiveTools,SshTransport,'real_model_live'
    if args.command=='compose':
        from .compose_workflow import ComposeWorkflow
        from .compose_tools import ComposeTools
        from .compose_transport import ComposeTransport
        workflow_class,tools_class,transport_class,mode=ComposeWorkflow,ComposeTools,ComposeTransport,'real_model_compose'
    if args.command=='online':
        from .online_workflow import OnlineWorkflow,OnlineTools
        from .compose_transport import ComposeTransport
        workflow_class,tools_class,transport_class,mode=OnlineWorkflow,OnlineTools,ComposeTransport,'real_model_online'
    if args.command=='feedback':
        from .feedback_workflow import FeedbackWorkflow,FeedbackTools
        from .compose_transport import ComposeTransport
        workflow_class,tools_class,transport_class,mode=FeedbackWorkflow,FeedbackTools,ComposeTransport,'real_model_feedback'

    if args.session is None and args.message is None:
        raise ValueError('A new live session requires --message')
    session = memory.load(args.session) if args.session else None
    if session is not None and session.mode != mode:
        raise ValueError('Live adapter cannot continue a session of another mode')
    release_id = session.observation.release_id if session and session.observation else None
    transport = transport_class(release_id)
    provider = None
    if args.message is not None or (args.command=='feedback' and session and not session.feedback_claimed and not session.result):
        default = Path('.work/cnf-agent/deepseek.local.json')
        path = args.config if args.config is not None else (default if default.exists() else None)
        provider = DeepSeekProvider(DeepSeekSettings.load(path))
        if args.command in ('online','feedback'):provider.settings=provider.settings.model_copy(update={'max_output_tokens':8192})
    try:
        workflow = workflow_class(memory, provider, tools_class(transport))
        session = session or workflow.create()
        if args.command=='online' and args.message is not None and session.operation_id:
            session=workflow.change(session.id,args.message)
        else:session = workflow.advance(session.id, args.message)
        deadline = time.monotonic() + (260 if args.command=='feedback' else 180)
        while (args.wait and session.result is None and session.phase in (Phase.EXECUTING, Phase.UNKNOWN)
               and time.monotonic() < deadline):
            time.sleep(5 if args.command=='feedback' else 8 if args.command=='online' else 3)
            session = workflow.advance(session.id)
        print(summary(session))
        return 0 if session.phase in (Phase.SUCCEEDED, Phase.WAITING, Phase.EXECUTING) else 1
    finally:
        if provider is not None:
            provider.close()
