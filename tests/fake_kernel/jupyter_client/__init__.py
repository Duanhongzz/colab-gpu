"""Stands in for jupyter_client on the mock runtime (tests/mock_colab.py puts it on PYTHONPATH).

A kernel's connection file names the mock's URL; running code there tells the mock that code ran in
that runtime's kernel, which is what Colab watches before it reclaims an idle runtime.
"""
import json
import urllib.request
import uuid


class BlockingKernelClient:
    def __init__(self, connection_file):
        self.connection_file = connection_file
        self.info = None

    def load_connection_file(self):
        with open(self.connection_file) as f:
            self.info = json.load(f)

    def start_channels(self):
        pass

    def wait_for_ready(self, timeout=None):
        pass

    def execute(self, code, silent=False, store_history=True):
        self.msg_id = uuid.uuid4().hex
        urllib.request.urlopen(urllib.request.Request(self.info['activity_url'], data=code.encode(), method='POST'),
                               timeout=10).read()
        return self.msg_id

    def get_shell_msg(self, timeout=None):
        return {'parent_header': {'msg_id': self.msg_id}, 'content': {'status': 'ok'}}

    def stop_channels(self):
        pass
