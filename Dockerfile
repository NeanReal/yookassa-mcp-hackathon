FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system --uid 10001 desk
COPY paydesk ./paydesk
COPY examples ./examples
USER desk
EXPOSE 8000
CMD ["uvicorn", "paydesk.web:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
