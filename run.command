#!/bin/zsh
cd -- "${0:A:h}"
if [[ ! -x .venv/bin/python ]]; then
  print 'Сначала установите окружение по инструкции README.md, раздел «Запуск».'
  read '?Нажмите Enter для выхода…'
  exit 1
fi
.venv/bin/python app.py
result=$?
if (( result != 0 )); then
  print 'Не удалось запустить приложение. Проверьте зависимости по README.md.'
  read '?Нажмите Enter для выхода…'
fi
exit $result
