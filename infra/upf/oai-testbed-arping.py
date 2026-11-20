#!/usr/bin/env python3
"""Prefer an actual permanent in-Pod neighbor; otherwise use the system ARP probe."""
import json
import os
import shutil
import subprocess
import sys

target = sys.argv[-1]
neighbors = json.loads(subprocess.check_output(['ip', '-j', 'neigh', 'show', 'to', target]))
permanent = [x for x in neighbors if 'PERMANENT' in x.get('state', []) and x.get('lladdr')]
if len(permanent) == 1:
    print('Permanent neighbor:', permanent[0]['lladdr'])
else:
    system_arping = shutil.which('arping', path='/usr/sbin:/usr/bin:/sbin:/bin')
    assert system_arping, 'System ARP probe is missing'
    os.execv(system_arping, ['arping', *sys.argv[1:]])
