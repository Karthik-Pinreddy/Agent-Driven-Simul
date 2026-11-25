FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml requirements.txt README.md ./
COPY copilot_sim ./copilot_sim
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir .
EXPOSE 8080 8090
ENTRYPOINT ["copilot-sim"]
CMD ["--help"]
