# data-sources-management

Интеграция OpenAI через подписку ChatGPT / Codex: [настройка панели `/openai`](о%20проекте/OpenAI%20через%20подписку.md).

Подключение Cinema MCP (заказ видео из чата, черновики, кадры, отмена/продолжение): [P5-CINEMA-MCP.md](P5-CINEMA-MCP.md).

P6.1 — творческая команда DSM, контракт раскадровки `cinema/storyboard/v1`, версии и согласования: [REPORT-P6.1.md](REPORT-P6.1.md), [схема](backend/storyboard/v1/README.md).
P6.2 — управляемые планы `orbit_storyboard`, контрольные кадры и draft через существующую очередь Cinema (принят после `REVIEW-P6.2.md`): [REPORT-P6.2.md](REPORT-P6.2.md).
P6.3 — сквозной творческий цикл через реальный чат DSM (заказ → раскадровка → согласование → draft → правка → rev2 → повторное согласование → новый draft) и отдельное явное final-разрешение: [REPORT-P6.3.md](REPORT-P6.3.md). P6.3-UX — простой диалог и видимый результат (карточки/шкала, «ОК», автоматический плеер и кадры, версии, QA-замечание, кнопка final): [REPORT-P6.3-UX.md](REPORT-P6.3-UX.md). Final не запускался; P6.3 ждёт ревью.

## Getting Started

First, run the development server:

```bash
npm run dev
```
docker compose up -d --build

./start.sh
bash run_real_chrome.sh

Open [http://localhost:3000](http://localhost:3000) with your browser to see the result.

You can start editing the page by modifying `app/page.tsx`. The page auto-updates as you edit the file.

## Learn More

To learn more, take a look at the following resources:

- [Next.js Documentation](https://nextjs.org/docs) - learn about Next.js features and API.
- [Learn Next.js](https://nextjs.org/learn) - an interactive Next.js tutorial.
- [v0 Documentation](https://v0.app/docs) - learn about v0 and how to use it.
