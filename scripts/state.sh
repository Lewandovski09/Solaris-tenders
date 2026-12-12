#!/usr/bin/env bash
# Память бота в ветке state.
#   bash scripts/state.sh load  — достать память в state/state.json
#   bash scripts/state.sh save  — записать state/state.json обратно (и прошлую версию в state-prev)
# Переменные:
#   STATE_KEY — если задан (секрет TENDERS_STATE_KEY), память хранится зашифрованной (state.enc).
#               Если в ветке ещё лежит открытый state.json, он читается, а при сохранении заменяется на state.enc.
#   REMOTE    — куда писать/откуда читать (по умолчанию origin).
# Главное правило: при любой ошибке чтения — остановиться, а не начинать с пустой памяти.
set -euo pipefail
REMOTE="${REMOTE:-origin}"
DIR="${STATE_DIR:-state}"
ITER=600000

valid_json() {  # непустой словарь
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if isinstance(d, dict) and d else 1)' "$1" 2>/dev/null
}

load() {
  mkdir -p "$DIR"
  rm -f "$DIR/state.json" "$DIR/.prev.json"
  # 0 — ветка есть, 2 — ветки нет (первый запуск). Любой другой код — сбой сети/доступа
  set +e
  git ls-remote --exit-code --heads "$REMOTE" state >/dev/null 2>&1
  rc=$?
  set -e
  if [ "$rc" = 2 ]; then
    echo "ветки state нет — первый запуск, начинаем с чистой памяти"
    return 0
  fi
  if [ "$rc" != 0 ]; then
    echo "::error::Не удалось прочитать ветку state (git ls-remote вернул $rc) — запуск остановлен, память не тронута"
    exit 1
  fi
  git fetch -q --depth=1 "$REMOTE" state
  if git cat-file -e FETCH_HEAD:state.enc 2>/dev/null; then
    if [ -z "${STATE_KEY:-}" ]; then
      echo "::error::В ветке state память зашифрована (state.enc), а секрет TENDERS_STATE_KEY не задан — запуск остановлен"
      exit 1
    fi
    tmp=$(mktemp)
    git cat-file blob FETCH_HEAD:state.enc > "$tmp"
    if ! openssl enc -d -aes-256-cbc -pbkdf2 -iter $ITER -pass env:STATE_KEY -in "$tmp" -out "$DIR/state.json.tmp" 2>/dev/null \
       || ! valid_json "$DIR/state.json.tmp"; then
      rm -f "$tmp" "$DIR/state.json.tmp"
      echo "::error::state.enc не расшифровался (неверный TENDERS_STATE_KEY или файл повреждён) — запуск остановлен, память не тронута"
      exit 1
    fi
    rm -f "$tmp"
    mv "$DIR/state.json.tmp" "$DIR/state.json"
    echo "память: зашифрованная"
  elif git cat-file -e FETCH_HEAD:state.json 2>/dev/null; then
    git cat-file blob FETCH_HEAD:state.json > "$DIR/state.json"
    echo "память: открытая${STATE_KEY:+ (будет зашифрована при сохранении)}"
  else
    echo "::error::В ветке state нет ни state.json, ни state.enc — запуск остановлен"
    exit 1
  fi
  cp "$DIR/state.json" "$DIR/.prev.json"
}

# дерево из одного файла с памятью (зашифрованной, если есть ключ) -> id коммита
mkcommit() {  # $1 — файл с JSON, $2 — сообщение
  local blob name
  if [ -n "${STATE_KEY:-}" ]; then
    openssl enc -aes-256-cbc -pbkdf2 -iter $ITER -salt -pass env:STATE_KEY -in "$1" -out "$1.enc"
    blob=$(git hash-object -w "$1.enc"); rm -f "$1.enc"; name=state.enc
  else
    blob=$(git hash-object -w "$1"); name=state.json
  fi
  # webhook/vercel.json с deploymentEnabled:false — чтобы Vercel (приёмник кнопок) не собирал ветки памяти
  vblob=$(printf '{"git":{"deploymentEnabled":false}}\n' | git hash-object -w --stdin)
  vtree=$(printf "100644 blob %s\tvercel.json\n" "$vblob" | git mktree)
  git commit-tree "$(printf "100644 blob %s\t%s\n040000 tree %s\twebhook\n" "$blob" "$name" "$vtree" | git mktree)" -m "$2"
}

save() {
  [ -f "$DIR/state.json" ] || { echo "памяти нет — нечего сохранять"; return 0; }
  if ! valid_json "$DIR/state.json"; then
    echo "::error::state.json пустой или повреждён — не сохраняю, в ветке state осталась прошлая версия"
    exit 1
  fi
  export GIT_AUTHOR_NAME=tenders-bot GIT_AUTHOR_EMAIL=tenders-bot@users.noreply.github.com
  export GIT_COMMITTER_NAME=tenders-bot GIT_COMMITTER_EMAIL=tenders-bot@users.noreply.github.com
  now=$(date -u +%FT%TZ)
  # прошлая версия памяти — в ветку state-prev (откат на шаг назад), в том же виде, что и основная
  if [ -f "$DIR/.prev.json" ] && valid_json "$DIR/.prev.json"; then
    prev=$(mkcommit "$DIR/.prev.json" "state-prev $now")
    git push -qf "$REMOTE" "$prev:refs/heads/state-prev" || echo "::warning::не обновилась state-prev"
  fi
  cur=$(mkcommit "$DIR/state.json" "state $now")
  git push -qf "$REMOTE" "$cur:refs/heads/state"
  echo "память сохранена${STATE_KEY:+ (зашифрована)}"
}

case "${1:-}" in
  load) load ;;
  save) save ;;
  *) echo "usage: state.sh load|save" >&2; exit 2 ;;
esac
