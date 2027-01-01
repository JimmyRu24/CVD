# CVD 1.0.0-rc.8 · Windows x64

**Pre-release for external testing.** Download video or audio from a permitted link, manage the queue and convert local files in an English or Russian console. This build retains the RC7 profile format, verifies both executables against the current build and includes GPL licensing and corresponding source. Clean Windows 10 and 11 acceptance is pending. The executable is unsigned.

1. Download `CVD-1.0.0-rc.8-Windows-x64.zip` and check its SHA-256 against the separate `SHA256SUMS.txt`.
2. Close CVD and back up `%LOCALAPPDATA%\CVD` before upgrading. Extract into a fresh folder and run **Start-CVD.cmd**.
3. Choose automatic or offline installation. FFmpeg, FFprobe and Deno are external downloads. Microsoft VC++ x64 v14 is required.

**Source** · Download `CVD-1.0.0-rc.8-Source.zip` free of charge here for the matching code, dependencies and build scripts. Original code is GPL-3.0-only. See LICENSE and THIRD-PARTY-NOTICES.txt.

## Русский

**Предварительный выпуск для внешнего тестирования.** Скачивание видео и аудио по разрешённой ссылке, очередь и конвертер. Формат профиля RC7 сохранён. Добавлены проверка происхождения сборки и соответствующие исходники. Проверка на чистых Windows 10 и 11 ещё предстоит. Цифровой подписи нет.

Сверьте SHA-256 архива Windows с отдельным файлом SHA256SUMS.txt. Перед обновлением закройте CVD и сделайте копию `%LOCALAPPDATA%\CVD`. Распакуйте в новую папку и откройте **Start-CVD.cmd**. Потребуется Microsoft VC++ x64 v14. Установку инструментов можно подтвердить или выбрать локальные архивы. Исходники с зависимостями доступны бесплатно в архиве Source рядом с Windows ZIP.
