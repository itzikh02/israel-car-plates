# Israel Car Plates Telegram Bot

A Telegram bot that receives Israeli car plate numbers as input and generates a detailed report with almost all possible information extracted from public government databases. This includes registration dates, technical specifications, and more.

---

## Features

- Input car plate numbers as text or send a photo of a car (automatic license plate recognition via Gemini Vision).
- Fetch and display:
  - Registration dates, test validity, ownership history, open recalls, disabled tag details
  - Vehicle specifications, safety features, new-car price list, and rarity in Israel
  - Support for private cars, motorcycles, heavy vehicles, public transport, inactive/cancelled vehicles, and heavy equipment (צמ"ה)
- Quick, concise reports with inline buttons for extended details
- Easy to use through Telegram chat interface

---

## Requirements

- Any running server
- Telegram account and bot from BotFather
- Python 3.11
- `python-telegram-bot` Python library

---

## Installation

1. Clone the repository and navigate into it:

```bash
git clone https://github.com/yourusername/israel-car-plates.git
cd israel-car-plates
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Set up environment variables (.env file):

- `TELEGRAM_TOKEN` — Your Telegram bot token from BotFather
- `LOGS_CHANNEL_ID` — Telegram channel ID, used as the logs channel (add the bot and grant message permissions).
- `ADMIN_ID` — Your Telegram user ID (used for admin commands and rate-limit exemption).
- `GEMINI_API_KEY` *(optional)* — Google Gemini API key to enable license plate recognition from photos. If omitted, text lookups continue to work normally.
- `GEMINI_MODEL` *(optional, default: `gemini-3.5-flash-lite`)* — Gemini model name for vision requests.
- `VISION_USER_PER_MINUTE` *(optional, default: `3`)* — Max photos per user per minute.
- `VISION_USER_PER_DAY` *(optional, default: `15`)* — Max photos per user per day.
- `MAX_DAILY_IMAGES` *(optional, default: `300`)* — Global daily circuit-breaker cap for Gemini Vision calls (alerts at 80% and 100%).

---

## Usage

1. Run the bot:

```bash
python bot.py
```

2. Open Telegram and start a chat with your bot.
3. Send an Israeli car plate number (e.g., `1234567` or `12-345-67`) or a photo of a vehicle.
4. Receive a detailed report about the vehicle.

---

## Bot commands



`/start` - Start the bot

`/stats` - *(Admin)* Show Gemini Vision usage statistics, latency, token counts, estimated cost, and top users

`/cleanup` - *(Admin)* Remove users who have blocked the bot from the DB

`/broadcast <Message>` - *(Admin)* Send a broadcast to all the bot subscribers

`/beta <Message>` - *(Admin)* Send a test broadcast to view the message as a subscriber.

---

## Security & Privacy

- This bot only fetches information available in public government records.
- Do not share sensitive personal information in the chat.
- Ensure Telegram keys and tokens are kept secret.

---

## Contributing

Contributions are welcome! You can:

- Add support for more detailed vehicle data
- Improve report formatting
- Add caching to reduce API calls

Please submit pull requests or open issues for suggestions.

---

## License

This project is licensed under the MIT License. See the `LICENSE` file for details.
