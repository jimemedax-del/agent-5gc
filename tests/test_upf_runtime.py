"""Native runtime acceptance must bind actual image, configuration and datapath."""
import copy
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('tested_upf_runtime',ROOT/'scripts/upf-runtime.py')
tool=importlib.util.module_from_spec(spec);spec.loader.exec_module(tool)


def fixture():
    profile,data=tool.material()
    container={'image':profile['image'],'command':['python3','/r3/entrypoint.py'],
        'env':[{'name':'OAI_QOS_TEST_CAPACITY_KBPS','value':'10000'},{'name':'OAI_QOS_FLOW_FQ_CODEL','value':'1'}],
        'volumeMounts':[{'name':'config','mountPath':'/r3'}]}
    deployment={'spec':{'replicas':1,'template':{'metadata':{'annotations':{'r3-upf-baseline':profile['profileId']}},
        'spec':{'containers':[container],'volumes':[{'name':'config','configMap':{'name':profile['configMap']}}]}}}}
    pod={'metadata':{},'spec':{'nodeName':'worker-upf'},'status':{'podIP':'10.42.1.50',
        'containerStatuses':[{'ready':True,'imageID':profile['image']}]}}
    configmap={'data':copy.deepcopy(data)}
    runtime=json.loads(data['config.json'].replace('__POD_IP__',pod['status']['podIP']))
    links=[{'ifname':name,'xdp':{'mode':3,'prog':{'id':123}}} for name in ['eth0','upfn6','upfdata']]
    return [profile,data,deployment,pod,configmap,runtime,links,'class htb 1:fffe root rate 10Mbit ceil 10Mbit\n']


class RuntimeTests(unittest.TestCase):
    def test_memory_reader_preserves_container_scope_in_both_mount_layouts(self):
        calls=[]
        def direct(*command):calls.append(command);return '12345\n'
        self.assertEqual(tool.memory_bytes(direct,'upf'),12345)
        self.assertEqual(calls[0][-1],'/sys/fs/cgroup/memory.current')
        calls.clear()
        def host_view(*command):
            calls.append(command)
            self.assertIn('/proc/self/cgroup',command[-1])
            return '54321\n'
        self.assertEqual(tool.memory_bytes(host_view,'upf',host_view=True),54321)
        with self.assertRaises(ValueError):tool.memory_bytes(lambda *a:'not-a-counter','upf')

    def test_native_operational_is_distinct_from_a_latency_or_radio_sla(self):
        value=tool.validate(*fixture())
        self.assertTrue(value['operational'])
        self.assertFalse(value['delaySlaVerified'])
        self.assertFalse(value['legacyProxyQosAllowed'])
        self.assertIn('OAI',value['signature'])

    def test_image_config_qos_capacity_and_real_attachment_drift_rejected(self):
        for change in ['image','actual-image','qos','capacity','source','pod-ip','xdp','unready','owner','mount','root']:
            with self.subTest(change=change):
                args=fixture();profile,data,dep,pod,cm,runtime,links,classes=args
                if change=='image':dep['spec']['template']['spec']['containers'][0]['image']='unapproved:latest'
                elif change=='actual-image':pod['status']['containerStatuses'][0]['imageID']='sha256:wrong'
                elif change=='qos':runtime['upf']['support_features']['enable_qos']=False
                elif change=='capacity':dep['spec']['template']['spec']['containers'][0]['env'][0]['value']='20000'
                elif change=='source':cm['data']['entrypoint.py']+='\nprint("foreign")'
                elif change=='pod-ip':runtime['nfs']['upf']['host']='10.42.1.99'
                elif change=='xdp':links[0]['xdp']={}
                elif change=='unready':pod['status']['containerStatuses'][0]['ready']=False
                elif change=='owner':dep['spec']['template']['metadata']['annotations'].clear()
                elif change=='mount':dep['spec']['template']['spec']['volumes'][0]['configMap']['name']='other'
                elif change=='root':args[-1]=classes.replace('10Mbit','20Mbit')
                with self.assertRaises(ValueError):tool.validate(*args)

    def test_oai_inner_interface_counts_do_not_use_outer_cni_as_a_fallback(self):
        s=importlib.util.spec_from_file_location('tested_m1_counters',ROOT/'scripts/cnf-m1.py')
        m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
        sample='eth0: 999 1 0 0 0 0 0 0 999 1\nupfdata: 100 1 0 0 0 0 0 0 200 1\n'
        self.assertEqual(m.path_counters(sample),(100,200))
        with self.assertRaises(RuntimeError):m.path_counters(sample.splitlines()[0])

    def test_registered_native_baseline_cannot_silently_fall_back_to_original(self):
        args=fixture();profile,data,dep,pod,*_=args
        pod['metadata']['name']='test-upf'
        dep['spec']['selector']={'matchLabels':{'nf':'upf'}}
        dep['spec']['template']['spec']['containers'][0]['image']=tool.ORIGINAL
        with patch('builtins.print'):
            def run(*command):
                if 'deployment' in command:return json.dumps(dep)
                if 'pods' in command:return json.dumps({'items':[pod]})
                if 'cm' in command:return json.dumps({'metadata':{'name':profile['configMap']}})
                raise AssertionError('Unexpected probe')
            with self.assertRaisesRegex(ValueError,'registered'):
                tool.observe(run,profile,data)

    def test_legacy_proxy_queue_command_is_rejected_before_any_mutation(self):
        s=importlib.util.spec_from_file_location('tested_legacy_queue',ROOT/'scripts/cnf-compose-runtime.py')
        m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
        with patch.object(m.f.core.upf_runtime,'observe',return_value={'legacyProxyQosAllowed':False}),patch.object(m.subprocess,'run') as run:
            with self.assertRaisesRegex(Exception,'Legacy proxy QoS'):
                m.write_tc('proxy',['qdisc add dev eth0 root htb'],ROOT/'unused')
            run.assert_not_called()


if __name__=='__main__':unittest.main()
