FROM python:3.11-slim

# Устанавливаем ffmpeg на уровне системы
RUN apt-get update && \
    apt-get install -y ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Копируем зависимости и устанавливаем их
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем остальной код
COPY . .

# Запускаем бота (убедитесь, что файл называется bot.py)
CMD ["python", "bot.py"]
