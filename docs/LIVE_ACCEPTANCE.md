# Первый приёмочный запуск Live

## Предлагаемый профиль

OpenAI Responses со снимком модели `gpt-4.1-2025-04-14`. На запуск предлагаются 250 000 токенов, 2 USD и 30 минут. По опубликованному стандартному тарифу OpenAI миллион входных токенов стоит 2 USD, кэшированных входных — 0,50 USD, выходных — 8 USD. При этих ставках даже 250 000 токенов по самой высокой цене дают 2 USD. CodeHead рассчитывает резерв перед каждой отправкой. Дедлайн начинается со старта запуска и включает время на решения автора и Runner. [Тариф OpenAI](https://openai.com/index/gpt-4-1/#pricing) · [R10](TECHNICAL_SPEC.md#r10) · [R12](TECHNICAL_SPEC.md#r12)

## Запуск

После согласования профиля задайте параметры в PowerShell из корня проекта. Ключ вводится скрыто и передаётся API и worker через окружение текущего процесса. Проверьте доступ к указанной модели в API-проекте OpenAI. [Общий запуск CodeHead](../README.md#запуск-на-windows)

```powershell
$env:CODEHEAD_LLM_PROVIDER = 'openai'
$env:CODEHEAD_LLM_MODEL = 'gpt-4.1-2025-04-14'
$env:CODEHEAD_LLM_PRICE_VERSION = 'openai-gpt-4.1-standard-v1'
$env:CODEHEAD_LLM_INPUT_USD_PER_MILLION = '2.00'
$env:CODEHEAD_LLM_CACHED_INPUT_USD_PER_MILLION = '0.50'
$env:CODEHEAD_LLM_OUTPUT_USD_PER_MILLION = '8.00'
$env:CODEHEAD_LLM_MAX_TOKENS = '250000'
$env:CODEHEAD_LLM_MAX_COST_USD = '2.00'
$env:CODEHEAD_LLM_MAX_DURATION_SECONDS = '1800'
$env:CODEHEAD_LLM_MAX_OUTPUT_TOKENS = '16384'

$liveSecret = Read-Host -Prompt 'OpenAI API key' -AsSecureString
$liveKeyPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($liveSecret)
try {
    $env:CODEHEAD_LLM_API_KEY = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($liveKeyPointer)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($liveKeyPointer)
    $liveSecret.Dispose()
}

try {
    npm run dev
} finally {
    $env:CODEHEAD_LLM_API_KEY = $null
}
```

1. Создайте проект `Clinic Live Acceptance` с описанием «Учебная клиника на синтетических данных. Врачи, пациенты и запись на приём. Нужны перенос, отмена и сообщение о конфликте слота. Использовать профиль clinic_demo/v1 и часовой пояс Asia/Yekaterinburg».
2. В панели управления проверьте модель и лимиты. Нажмите «Запустить». В журнале проследите шаги PM, Architect и CTO. Проверьте предложенную архитектуру и примите решение.
3. Откройте исходники и manifest готовой ревизии. После одобрения CodeHead запускает проверку Python, внешний HTTP-набор и сборку фронтенда. Runner выполняет одобренный код в режиме `process_only`. [R09](TECHNICAL_SPEC.md#r09)
4. После успешной доставки откройте «Preview» и дождитесь готовности. На синтетических данных проверьте создание, перенос и отмену записи. Остановите preview и скачайте ZIP аудита из Replay. [Работа с Replay](REPLAY_REPORT.md#короткий-показ)

## Доказательства для приёмки

| Критерий | Что сохранить |
|---|---|
| A01 | Manifest кандидата и ZIP доставки. Сверить, что файлы Clinic, созданные в этом запуске, имеют происхождение `generated`, а неизменённые файлы каркаса — `template`. |
| A02 | ID запуска, результаты и версии входов всех семи ролей. Сверить по trace, какие артефакты использовали следующие задачи. Зафиксировать модель, токены, фактическую стоимость, длительность и исход. |
| A14 | Успешные отчёты сборки и smoke с хэшем пакета, состояние готового preview и результат проверки форм. |

При блокировке сохраните её причину, последний подтверждённый результат, расход и статус попытки. Неизвестный расход обозначается как неизвестный. Критерии оцениваются по записанным результатам запуска. [A01–A18](TECHNICAL_SPEC.md#acceptance)

## Предпусковая проверка от 30 ноября 2026 года

Супервизор поднял API, worker и Vite на отдельной PostgreSQL `codehead_test`. `/api/capabilities` через Vite вернул предложенную модель, тариф и лимиты. В проверке использовалось тестовое значение ключа. Итог в базе — `runs=0`, `attempts=0`. Кэш `clinic_demo/v1` имеет статус `available`, блок запуска прошёл проверку синтаксиса в Windows PowerShell 5.1.
