FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY skills/crypto-regime-analyzer /app/skills/crypto-regime-analyzer
COPY skills/library /app/skills/library
COPY agent/ /app/agent/
COPY desk/gate_logic.py /app/agent/gate_logic.py
RUN useradd -m -u 10001 agent
USER agent
WORKDIR /app/agent
CMD ["python", "main.py"]
