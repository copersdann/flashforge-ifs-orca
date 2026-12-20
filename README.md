# FlashForge IFS Studio — плагин OrcaSlicer для Flashforge AD5X

[![Release](https://img.shields.io/github/v/release/copersdann/flashforge-ifs-orca?label=release)](https://github.com/copersdann/flashforge-ifs-orca/releases/latest)
[![tests](https://github.com/copersdann/flashforge-ifs-orca/actions/workflows/tests.yml/badge.svg)](https://github.com/copersdann/flashforge-ifs-orca/actions/workflows/tests.yml)

Аналог IFS-части **Flash Studio Desktop** внутри OrcaSlicer, работающий
**со стоковой прошивкой FlashForge AD5X** через LAN HTTP API (порт `8898`).
Дополнительно поддерживается Moonraker / Z-Mod (порт `7125`).

## Что умеет

- Вкладка **FlashForge IFS** в главном окне OrcaSlicer:
  - статус принтера (онлайн, состояние, модель, прошивка, файл, прогресс, слои,
    температуры сопла/стола/камеры, активный слот, свет);
  - 4 слота IFS: материал, цвет с названием из палитры AD5X, готовность/активность;
  - **Load / Unload / Cancel** (`ms_cmd` 0/1/2), смена материала и цвета
    (`msConfig_cmd`), пауза/продолжить/отмена/очистка пластины;
  - маппинг филаментов проекта `T0…Tn` → слоты IFS с авто-подбором по материалу
    и цвету и ручной корректировкой;
  - загрузка G-code (`/uploadGcode`) с `materialMappings`, `useMatlStation`,
    `gcodeToolCnt` и опциями калибровки; печать с принтера (`/printGcode`);
    поддержка `.gcode` и `.3mf` (извлекается `Metadata/plate_N.gcode`);
  - автоматическая подстановка пути последнего экспорта из OrcaSlicer;
  - настраиваемые таймауты команд IFS и загрузки G-code;
  - человекочитаемые стадии работы станции (`stateAction`/`stateStep`);
  - авто-подбор только по слот с филаментом;
  - сохранение настроек подключения в `settings.json` плагина.
- Script **«FlashForge IFS: диагностика»** — отчёт по связи, слотам и маппингу.
- Slicing-pipeline **«FlashForge IFS: запомнить G-code»** — запоминает путь экспорта.

## Установка

Скопируйте `plugin/flashforge_ifs.py` в каталог данных OrcaSlicer:

```
%APPDATA%\OrcaSlicer\orca_plugins\flashforge_ifs\flashforge_ifs.py
```

Перезапустите OrcaSlicer. В **File > Plugins...** появятся три capability.
Подробная инструкция — в [docs/flashforge_ifs.md](docs/flashforge_ifs.md).

## Настройка

Вкладка **FlashForge IFS** → **Подключение и настройки**:

| Поле | Значение |
|---|---|
| Протокол | `FlashForge LAN API (сток, порт 8898)` (по умолчанию) |
| IP принтера | IP AD5X, например `192.168.1.183` |
| Порт FlashForge | `8898` |
| Серийный номер | из меню принтера «О принтере» |
| Check Code | код доступа LAN на экране принтера |

> [!IMPORTANT]
> На принтере включите **LAN Only Mode**. Без него `/detail` возвращает `-2`,
> неверные Serial/Check Code — код `1`.

## Проверки

```powershell
python tests\validate_plugins.py plugin
python tests\test_flashforge_ifs.py
```

`test_flashforge_ifs.py` поднимает локальный мок стокового API и Moonraker
и проверяет 111 сценариев (без реального принтера).

## Совместимость

OrcaSlicer 2.5.4 / встроенный Python 3.12. Плагин использует только stdlib.

## Лицензия

MIT.
