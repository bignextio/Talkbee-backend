
from fastapi import FastAPI

app = FastAPI(
    title="TalkBee API",
    description="Backend REST API for TalkBee",
    version="1.0.0"
)

@app.get("/")
def home():
    return {"message": "Welcome to TalkBee API"}

@app.get("/health")
def health_check():
    return {"status": "healthy"}
