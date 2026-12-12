#!/usr/bin/env bash
# Ветка inbox: сюда приёмник на Vercel (webhook/api/tg.js) кладёт нажатия кнопок и сообщения боту.
#   bash scripts/inbox.sh init   — создать ветку, если её нет (режим webhook)
#   bash scripts/inbox.sh fetch  — достать файлы в папку inbox/ (нет ветки — ничего не делает)
#   bash scripts/inbox.sh prune  — убрать из ветки обработанные файлы (номер события < tg_offset из памяти).
#                                  Вызывается только после того, как память с новым tg_offset сохранена.
# REMOTE — куда (по умолчанию origin), INBOX_DIR — папка (по умолчанию inbox), STATE_DIR — где state.json.
set -euo pipefail
REMOTE="${REMOTE:-origin}"
DIR="${INBOX_DIR:-inbox}"
export GIT_AUTHOR_NAME=tenders-bot GIT_AUTHOR_EMAIL=tenders-bot@users.noreply.github.com
export GIT_COMMITTER_NAME=tenders-bot GIT_COMMITTER_EMAIL=tenders-bot@users.noreply.github.com

has_branch() {
  set +e
  git ls-remote --exit-code --heads "$REMOTE" inbox >/dev/null 2>&1
  local rc=$?
  set -e
  return $rc
}

init() {
  if has_branch; then echo "ветка inbox уже есть"; return 0; fi
  # webhook/vercel.json с deploymentEnabled:false — чтобы Vercel не собирал эту ветку
  vblob=$(printf '{"git":{"deploymentEnabled":false}}\n' | git hash-object -w --stdin)
  vtree=$(printf "100644 blob %s\tvercel.json\n" "$vblob" | git mktree)
  rblob=$(printf 'Нажатия кнопок для бота тендеров (зашифрованы). Бот удаляет их сам.\n' | git hash-object -w --stdin)
  tree=$(printf "100644 blob %s\tREADME.md\n040000 tree %s\twebhook\n" "$rblob" "$vtree" | git mktree)
  git push -q "$REMOTE" "$(git commit-tree "$tree" -m inbox):refs/heads/inbox"
  echo "ветка inbox создана"
}

fetch() {
  mkdir -p "$DIR"
  if ! has_branch; then echo "ветки inbox нет"; return 0; fi
  git fetch -q --depth=1 "$REMOTE" inbox
  n=0
  while read -r path; do
    case "$path" in inbox/*.txt) ;; *) continue ;; esac
    git cat-file blob "FETCH_HEAD:$path" > "$DIR/$(basename "$path")"
    n=$((n + 1))
  done < <(git ls-tree -r --name-only FETCH_HEAD)
  echo "inbox: файлов $n"
}

prune() {
  has_branch || return 0
  off=$(python3 -c 'import json,os,sys; print(int(json.load(open(os.path.join(os.environ.get("STATE_DIR","state"),"state.json"), encoding="utf-8")).get("tg_offset", 0)))')
  [ "$off" -gt 0 ] || return 0
  # приёмник мог добавить новые файлы, пока шёл запуск: берём свежую ветку и удаляем только обработанные, без -f
  for i in 1 2 3 4 5; do
    git fetch -q --depth=1 "$REMOTE" inbox
    head=$(git rev-parse FETCH_HEAD)
    idx=$(mktemp); rm -f "$idx"
    GIT_INDEX_FILE="$idx" git read-tree "$head"
    gone=0
    while read -r path; do
      case "$path" in inbox/*.txt) ;; *) continue ;; esac
      id=$(basename "$path" .txt)
      if [[ "$id" =~ ^[0-9]+$ ]] && [ "$id" -lt "$off" ]; then
        GIT_INDEX_FILE="$idx" git rm -q --cached "$path"; gone=$((gone + 1))
      fi
    done < <(git ls-tree -r --name-only "$head")
    if [ "$gone" = 0 ]; then rm -f "$idx"; echo "inbox: нечего удалять"; return 0; fi
    tree=$(GIT_INDEX_FILE="$idx" git write-tree); rm -f "$idx"
    if git push -q "$REMOTE" "$(git commit-tree "$tree" -p "$head" -m "inbox: обработано $gone"):refs/heads/inbox"; then
      echo "inbox: удалено $gone"; return 0
    fi
    sleep 2
  done
  echo "::warning::inbox не почистился — не страшно, бот пропускает уже обработанные события"
}

case "${1:-}" in
  init) init ;;
  fetch) fetch ;;
  prune) prune ;;
  *) echo "usage: inbox.sh init|fetch|prune" >&2; exit 2 ;;
esac
