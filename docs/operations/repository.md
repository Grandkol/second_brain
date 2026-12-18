# Проверка репозитория

Храните личный Vault, выгрузки Telegram, секреты и копии БД вне проекта. [Правила Git](../../.gitignore) и [правила Docker](../../.dockerignore) проверяют только имена. Они не распознают секрет в обычном файле. Git продолжает отслеживать уже добавленные файлы.

Каталоги с именем `Vault` исключены при любом регистре букв. Исключение сделано для исходников непосредственно в `src/second_brain/vault/`. Имя файла должно начинаться с латинской буквы или `_` и заканчиваться на `.py`. Вложенные каталоги исключены.

## Состав ревизии

В корне проекта выполните `test -e .git || git init`. При повторном запуске команда сохранит историю и рабочие изменения. Проверьте `git status --short --untracked-files=all` и `git ls-files`. Добавляйте только проверенные пути. Перед коммитом просмотрите `git diff --cached` локально.

После коммита сверяйте список файлов первой ревизии через `git ls-tree -r --name-only "$(git rev-list --max-parents=0 HEAD)"`. В ней должны быть README, AGENTS, словарь и документы из `docs/`. Скиллы в `.agents/`, черновики в `.scratch/` и настройки IDE остаются локальными. Для проверки последней ревизии выполните `git clone --no-local . "$(mktemp -d)"` и откройте в копии инструкцию по ссылке из README.

## Проверка исключений

Из корня запустите блок в Bash. Нужны Git, GNU tar, jq и локальный Docker с классическим сборщиком. В контекст попадут только копии правил и тестовые файлы. Контейнеры не запускаются, образ не публикуется.

```bash
(
  set -euo pipefail
  tmp=$(mktemp -d)
  echo "$tmp"
  mkdir "$tmp/probe"
  cp .gitignore .dockerignore "$tmp/probe/"
  cd "$tmp/probe"
  git init -q --template=
  for dir in . nested; do
    mkdir -p "$dir"/{Vault,ChatExport_01,DataExport_01,.idea,.venv,.cache,.agents,.scratch}
    touch "$dir"/{.env,.pgpass,pgpass.conf,bot.key,db.dump,backup.zip}
    touch "$dir"/{Vault/note.md,ChatExport_01/result.json,DataExport_01/photo.jpg}
    touch "$dir"/{.idea,.venv,.cache,.agents,.scratch}/marker
  done
  mkdir -p src/second_brain/vault/secrets
  touch src/second_brain/vault/{note.md,.pgpass,.secrets.py,secrets/token.py,reader.py}
  touch nested/control.py
  printf '%s\n' 'FROM scratch' 'COPY . /context/' >Dockerfile
  git -c core.excludesFile=/dev/null add .
  git ls-files
  DOCKER_BUILDKIT=0 docker build --network=none --no-cache --iidfile "$tmp/id" .
  cd "$tmp"
  docker image save -o image.tar "$(cat id)"
  layer=$(tar -xOf image.tar manifest.json | jq -er '.[0].Layers[0]')
  tar -xOf image.tar "$layer" >layer.tar
  tar -tf layer.tar | grep -v '/$'
)
```

В каждом списке ожидаются ровно пять файлов — `.gitignore`, `.dockerignore`, `Dockerfile`, `nested/control.py` и `src/second_brain/vault/reader.py`. В слое Docker пути начинаются с `context/`. Любое расхождение требует проверки правил до сборки проекта. Для повторного запуска используйте новый временный каталог.
