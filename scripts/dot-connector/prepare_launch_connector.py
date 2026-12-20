"""Stage only the Dot adapter overlay. Leave the shared ordinary-worker client pinned."""
import argparse
import hashlib
from pathlib import Path


SOURCE = {
    'adapter.py': 'b56ab7b1cc64ad39d7c9edfa76c38c5aefc24f710df78c39ad33f82fbfc6d6ff',
    'issue_workflow.py': '747cf2ce8811abbae359d0e993ede902e3a293ccaf8a77c24ba36e2c4a2463f5',
    'followup_dispatch.py': '65fedd7bd29458c9b0e50c2371d6e069961382d38ac6342f982ac52f549a6fd1',
}


def prepare(source, out):
    files = {name: (source / name).read_bytes() for name in SOURCE}
    for name, value in files.items():
        if hashlib.sha256(value).hexdigest() != SOURCE[name]:
            raise ValueError('Review changed connector ' + name)
    adapter = files['adapter.py'].decode()
    patches = {
        'import issue_workflow\n': 'import dot_issue_workflow as issue_workflow\nimport launch_delivery as receipt_delivery\n',
        '    adapter = Adapter(upstream)\n': (
            '    adapter = Adapter(upstream)\n'
            '    receipt_delivery.install(issue_workflow, sys.modules[__name__], limit=8)\n'),
    }
    for before, after in patches.items():
        if adapter.count(before) != 1:
            raise ValueError('Review the adapter entry point')
        adapter = adapter.replace(before, after)
    overlay = {'adapter.py': adapter.encode(),
               'dot_issue_workflow.py': Path(__file__).with_name('issue_workflow.py').read_bytes(),
               'launch_delivery.py': Path(__file__).with_name('launch_delivery.py').read_bytes()}
    out.mkdir(mode=0o700, exist_ok=False)
    for name, data in overlay.items():
        compile(data, name, 'exec')
        with (out / name).open('xb') as stream:
            stream.write(data)
        print(hashlib.sha256(data).hexdigest(), name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepare(args.source, args.output)
