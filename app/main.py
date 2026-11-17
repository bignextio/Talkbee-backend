
from fastapi import FastAPI
from app.api.routes.auth import router as auth_router
from app.api.routes.profile import router as profile_router
from app.api.routes.support_tickets import router as support_tickets_router
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(
    title="TalkBee API",
    description="Backend REST API for TalkBee",
    version="1.0.0"
)



app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5500",
        "http://127.0.0.1:5500",
        "http://localhost:5501",
        "http://127.0.0.1:5501",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],

)


# Register authentication endpoints
app.include_router(auth_router)
app.include_router(profile_router)
app.include_router(support_tickets_router)


@app.get("/")
def home():
    return {"message": "Welcome to TalkBee API"}

@app.get("/health")
def health_check():
    return {"status": "healthy"}
