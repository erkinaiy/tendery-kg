"""Часы: запускают сбор и бота вовремя, потому что расписание GitHub (cron) пропускает запуски.

Как это работает:
- Файл .github/workflows/chasy.yml ждёт 15 минут (ожидание делает сам GitHub через
  окружение «pauza-15-min», компьютер в это время не занят), потом вызывает этот файл
  и ставит следующий такой же запуск. Получается цепочка.
- Если цепочка вдруг прервётся, её заново запустит бот при ближайшем запуске по cron.

Команды:
  python collector/clock.py tik     один шаг часов: бот, сбор (если пора) и следующий шаг
  python collector/clock.py strazh  проверка: пора ли собирать и жива ли цепочка
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

BISHKEK = timezone(timedelta(hours=6))
SLOTS = (8, 11, 14, 17, 20)   # часы сбора по Бишкеку
LAST_HOUR = 22                # позже сбор не начинаем, ждём утра
ALIVE = ("waiting", "queued", "pending", "requested", "in_progress")


def current_slot(now):
    """Начало последнего наступившего часа сбора за сегодня или None."""
    past = [h for h in SLOTS if h <= now.hour]
    if not past or now.hour >= LAST_HOUR:
        return None
    return now.replace(hour=past[-1], minute=0, second=0, microsecond=0)


def collect_due(now, runs):
    """Пора собирать, если после начала текущего часа сбора ещё не было запуска."""
    slot = current_slot(now)
    if not slot:
        return False
    return not any(datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) >= slot
                   and r.get("conclusion") != "cancelled" for r in runs)


def bot_due(now):
    """Днём бот отвечает каждые 15 минут, ночью примерно раз в час."""
    return 8 <= now.hour < 22 or now.minute < 16


def chain_alive(runs, me=""):
    return any(r["status"] in ALIVE and str(r["id"]) != str(me) for r in runs)


# ---------------------------------------------------------------- GitHub API

def api(path, data=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body) if body else None


def runs(workflow):
    return api(f"{workflow}/runs?branch=main&per_page=20")["workflow_runs"]


def start(workflow):
    api(f"{workflow}/dispatches", {"ref": "main"})
    print("Запустил", workflow, flush=True)


def attempt(fn, *a):
    """Сбой одного шага не должен останавливать остальные."""
    try:
        fn(*a)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Не получилось {a}: {type(e).__name__} {getattr(e, 'code', '')}", flush=True)
        return False


def main(cmd):
    now = datetime.now(BISHKEK)
    print(f"{now:%d.%m.%Y %H:%M} по Бишкеку", flush=True)

    def maybe_collect(wf):
        if collect_due(now, runs(wf)):
            start(wf)

    def next_tick(wf):
        if not chain_alive(runs(wf), os.environ.get("GITHUB_RUN_ID") if cmd == "tik" else ""):
            start(wf)
        else:
            print("Следующий шаг часов уже стоит", flush=True)

    if cmd == "tik" and bot_due(now):
        attempt(start, "bot.yml")
    attempt(maybe_collect, "collect.yml")
    ok = attempt(next_tick, "chasy.yml") or attempt(next_tick, "chasy.yml")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main(sys.argv[1])
