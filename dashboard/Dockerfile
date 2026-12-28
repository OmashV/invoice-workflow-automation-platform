FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10002 streamlit \
    && useradd --uid 10002 --gid streamlit --create-home streamlit \
    && chown streamlit:streamlit /app
COPY --chown=streamlit:streamlit . .
USER streamlit
EXPOSE 8501
CMD ["python", "-m", "streamlit", "run", "main.py", "--server.address=0.0.0.0", "--server.port=8501"]
