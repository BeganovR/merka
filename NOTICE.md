# Источники и сторонние компоненты

- `foodbot/data/foods.json`: выборка из [USDA FoodData Central, SR Legacy](https://fdc.nal.usda.gov/), апрель 2018. [Условия использования данных USDA](https://fdc.nal.usda.gov/data-documentation.html). База в общественном достоянии (CC0). В каждой записи указан источник.
- [Open Food Facts](https://world.openfoodfacts.org/data) запрашивается по сети. Его база распространяется по ODbL. Сторонние данные, фотографии и товарные знаки не переходят под MIT проекта.
- Клиенты Telegram, Health Connect Webhook, BLE Scale Sync, Android SDK и модели ИИ не включены в исходники. Действуют лицензии и условия их разработчиков. Версии Python-зависимостей зафиксированы в `uv.lock`.
- Расход энергии — приближённая оценка с допущениями, не реализация или сертификация [NIH Body Weight Planner](https://www.niddk.nih.gov/bwp).
