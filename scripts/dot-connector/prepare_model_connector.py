"""Build a Dot-only overlay from the reviewed connector without changing shared workers."""
import argparse
import hashlib
from pathlib import Path


SOURCE = {
    'adapter.py': '06af970715e521202b4fe594704b6cbe52d6cca3e08122e58b4067185b96c024',
    'launcher.py': 'cc6d6179c2f32b80075f0178489571195ebe4807eeee5e8c5f6cfc81d07d4e9d',
    'followup_dispatch.py': '65fedd7bd29458c9b0e50c2371d6e069961382d38ac6342f982ac52f549a6fd1',
    'followup_checkout.py': '8dd7f10f50d329d5ec453a90fd3d0a8ac3b504a53fa049f73a6e057afbcc278c',
}


def change(text, before, after):
    if text.count(before) != 1:
        raise ValueError('Review changed connector entry point')
    return text.replace(before, after)


def prepare(source, out):
    files = {name: (source / name).read_bytes() for name in SOURCE}
    for name, value in files.items():
        if hashlib.sha256(value).hexdigest() != SOURCE[name]:
            raise ValueError('Review changed connector ' + name)
    adapter = change(files['adapter.py'].decode(), 'import followup_dispatch\n',
                     'import codex_selection\nimport dot_followup_dispatch as followup_dispatch\n')
    adapter = change(adapter, '''                if set(args) & launcher.SELECTION:
                    dispatch = local_followup(args)
                else:
                    dispatch = followup_dispatch.dispatch(sys.modules[__name__], args)''',
                     '                dispatch = codex_selection.followup(sys.modules[__name__], args)')
    adapter = change(adapter, 'With saved selection, retain request_id',
                     'Codex accepts model_id and reasoning_id. Omit both to keep the saved selection or profile. Retain request_id')
    adapter = change(adapter, '    from workspace_issue_context import require_issue_context\n',
                     '    codex_selection.selection(args)\n    from workspace_issue_context import require_issue_context\n')
    adapter = change(adapter, '            if name in issue_workflow.NAMES:\n',
                     '''            if name in issue_workflow.NAMES:
                if name == "create_issue_and_start_workspace":
                    codex_selection.selection(args)
''')

    dispatch = change(files['followup_dispatch.py'].decode(), 'import followup_checkout\n',
                      'import followup_checkout\nimport codex_selection\n')
    dispatch = change(dispatch, "if set(args) - {'session_id', 'prompt', 'request_id'}:",
                      "if set(args) - {'session_id', 'prompt', 'request_id'} - codex_selection.FIELDS:")
    dispatch = change(dispatch, '    with journal() as db:\n        previous = saved_receipt',
                      '''    overrides = codex_selection.selection(args)
    digest = codex_selection.bind_digest(digest, overrides)
    with journal() as db:
        previous = saved_receipt''')
    dispatch = change(dispatch, 'session=? AND digest=? AND uncertain=1 LIMIT 1\',\n                         (sid, digest)',
                      """session=? AND substr(digest,1,64)=? AND uncertain=1 LIMIT 1',
                         (sid, digest[:64])""")
    dispatch = change(dispatch, 'different session or prompt.', 'different session, prompt or model selection.')
    # Revalidate the original saved selection in prepared(). Only the request
    # body gets the overrides. The draft, custody checks and queue stay intact.
    dispatch = change(dispatch, '    original = draft_snapshot(api, sid) if',
                      '''    selected = codex_selection.selected_config(config, overrides)
    original = draft_snapshot(api, sid) if''')
    dispatch = change(dispatch, "'executor_config': config,", "'executor_config': selected,")

    out.mkdir(mode=0o700, exist_ok=False)
    for name, data in {'adapter.py': adapter, 'dot_followup_dispatch.py': dispatch,
                       'codex_selection.py': Path(__file__).with_name('codex_selection.py').read_text()}.items():
        compile(data, name, 'exec')
        with (out / name).open('x') as stream:
            stream.write(data)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepare(args.source, args.output)
