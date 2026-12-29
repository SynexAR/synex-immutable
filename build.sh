#!/bin/bash
set -e

cd "$(dirname "$0")"

PACKAGE_NAME="synex-immutable"
VERSION="$(dpkg-parsechangelog -S Version)"
TARBALL="../${PACKAGE_NAME}_${VERSION}.tar.gz"
SOURCE_ROOT="${PACKAGE_NAME}-${VERSION}"
VERSION_FILE="src/synex_immutable/__init__.py"

echo "==> Synchronizing application version"
python3 - "${VERSION_FILE}" "${VERSION}" <<'PY'
import re
import sys
from pathlib import Path

version_file = Path(sys.argv[1])
version = sys.argv[2]
source = version_file.read_text(encoding="utf-8")
assignment_count = len(re.findall(r"(?m)^__version__\s*=", source))
assignment = re.compile(r'''(?m)^__version__\s*=\s*("[^"\n]*"|'[^'\n]*')\s*$''')
matches = list(assignment.finditer(source))
if assignment_count != 1 or len(matches) != 1:
    raise SystemExit(
        f"ERROR: expected exactly one unambiguous __version__ assignment in {version_file}"
    )
replacement = f'__version__ = "{version}"'
version_file.write_text(
    source[: matches[0].start()] + replacement + source[matches[0].end() :],
    encoding="utf-8",
)
PY

echo "==> Cleaning local build artifacts"
rm -rf \
    debian/.debhelper \
    debian/synex-immutable \
    debian/tmp \
    debian/files \
    debian/debhelper-build-stamp \
    debian/*.debhelper* \
    debian/*.substvars
find . -type d -name __pycache__ -prune -exec rm -rf {} +
find . -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

echo "==> Cleaning parent package artifacts"
# Remove only artifacts for the current canonical build. Never remove
# source checkpoints, e.g. *-iteration-1.tar.gz.
rm -f "../${PACKAGE_NAME}_${VERSION}_"*.deb \
      "../${PACKAGE_NAME}_${VERSION}_"*.buildinfo \
      "../${PACKAGE_NAME}_${VERSION}_"*.changes \
      "../${PACKAGE_NAME}_${VERSION}.dsc" \
      "${TARBALL}" \
      "../${PACKAGE_NAME}_${VERSION}.tar.xz"

chmod +x \
    build.sh \
    src/bin/synex-immutable \
    src/bin/synex-immutable-mount-state \
    src/bin/synex-immutable-health-check \
    src/bin/synex-immutable-bootstrap-gen1 \
    src/grub/09_synex-immutable \
    src/initramfs/synex-immutable \
    debian/synex-immutable.postinst \
    debian/synex-immutable.postrm \
    debian/rules

echo "==> Creating source tarball: ${TARBALL}"
tar --create --gzip --file="${TARBALL}" \
    --transform="s,^,${SOURCE_ROOT}/," \
    --exclude='.git' \
    --exclude='.git/*' \
    --exclude='debian/.debhelper' \
    --exclude='debian/debhelper-build-stamp' \
    --exclude='debian/synex-immutable' \
    --exclude='debian/tmp' \
    --exclude='debian/files' \
    --exclude='debian/*.substvars' \
    --exclude='debian/*.debhelper*' \
    --exclude='*/__pycache__' \
    --exclude='*.pyc' \
    src tests debian build.sh README-ES.md README-EN.md

echo "==> Building Debian package"
dpkg-buildpackage -b -us -uc

DEB="../${PACKAGE_NAME}_${VERSION}_all.deb"
if [ ! -f "${DEB}" ]; then
    echo "ERROR: expected package was not created: ${DEB}" >&2
    exit 1
fi

echo "Package created: ${DEB}"
ls -l "${DEB}" ../${PACKAGE_NAME}_${VERSION}_*.buildinfo ../${PACKAGE_NAME}_${VERSION}_*.changes 2>/dev/null || true
echo
echo "Install with:"
echo "  sudo apt install ${DEB}"
echo "  sudo dpkg -i ${DEB}"
echo "  sudo apt -f install"
