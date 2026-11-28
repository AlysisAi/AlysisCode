#!/bin/sh
# The Cloud, Mac and Windows guest images use the same Debian desktop.
set -eu
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    locales libreoffice-l10n-de libreoffice-l10n-el libreoffice-l10n-es \
    libreoffice-l10n-fr libreoffice-l10n-zh-cn
for language in de_DE el_GR en_US es_ES fr_FR zh_CN; do
    localedef -i "$language" -f UTF-8 "$language.UTF-8"
    test "$(LC_ALL="$language.UTF-8" locale charmap)" = UTF-8
done
