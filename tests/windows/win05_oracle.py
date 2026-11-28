"""WIN-05 independent rollback oracle and deliberately damaged ZIP fixtures."""
from pathlib import Path
import zipfile

from win03_oracle import digest, manifest, require

INDEX = 'LLMCouncilWeb/_internal/frontend/dist/index.html'


def fault_package(source, destination, case):
    """Keep the genuine native EXE; alter only its bundled UI readiness input."""
    require(case in ('wrong-ui', 'missing-ui'), 'unknown fault')
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(destination, 'w') as damaged:
        require(original.namelist().count(INDEX) == 1, 'candidate index missing or ambiguous')
        for entry in original.infolist():
            if entry.filename == INDEX:
                if case == 'wrong-ui':
                    damaged.writestr(entry, b'<!doctype html><html><body>Broken candidate</body></html>')
            else:
                damaged.writestr(entry, original.read(entry))
    Path(str(destination) + '.sha256').write_text(f'{digest(destination)}  {Path(destination).name}\n', encoding='ascii')


def assert_restored(target, prior_manifest, shortcut, shortcut_hash):
    require(Path(target).is_dir(), 'previous installation missing after rollback')
    require(manifest(target) == prior_manifest, 'previous installation bytes not restored')
    require(Path(shortcut).is_file() and digest(shortcut) == shortcut_hash,
            'previous desktop shortcut changed')
    require(not list(Path(target).parent.glob('LLMCouncilWeb.backup-*')),
            'rollback left previous installation stranded in backup')
