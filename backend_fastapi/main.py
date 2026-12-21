import os
import warnings
warnings.filterwarnings("ignore")
import pdfplumber

from fastapi import FastAPI, Depends, HTTPException, UploadFile, Form, File, Path, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_validator, model_validator, EmailStr
from typing import List, Dict, Any, Annotated
import uvicorn

# Load environment variables cleanly
from dotenv import load_dotenv
load_dotenv()

import models, database, utils
from io import BytesIO
from uuid import uuid4
from blob_storage import BlobStorage


app = FastAPI(title="Resume Coach AI Engine")

# CORS Middleware (Perfectly mirrors Django-CORS-Headers)
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

import hashlib

class RegisterPayload(BaseModel):
    email: EmailStr
    name: Annotated[str, Field(min_length= 1, max_length= 100, description="Name of the User logging in ")]
    password: Annotated[str, Field(min_length=8, max_length= 15, description= "Select a strong password between 8-15 characters")]

@app.post("/api/register/")
def register(payload: RegisterPayload, db: Session = Depends(database.get_db)):
    existing = db.query(models.User).filter(models.User.email == payload.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="EMAIL_EXISTS")
    if not payload.password:
        raise HTTPException(status_code=400, detail="Missing matching password input")
    hashed = hashlib.sha3_512(payload.password.encode()).hexdigest()
    user = models.User(email=payload.email, name=payload.name, password_hash=hashed)
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": str(user.id), "user": {"id": user.id, "name": user.name, "email": user.email, "is_pro": bool(user.is_pro)}}

class LoginPayload(BaseModel):
    email: EmailStr
    password: str = None
    is_oauth: bool = False
    name: str = None

@app.post("/api/google-login/")
def google_login(payload: dict, db: Session = Depends(database.get_db)):
    from google.oauth2 import id_token
    import google.auth.transport.requests
    
    token = payload.get("credential")
    if not token:
        raise HTTPException(status_code=400, detail="Missing Token")
         
    try:
        request = google.auth.transport.requests.Request()
        idinfo = id_token.verify_oauth2_token(token, request, "541990120066-u0ifhuki32pdpddv5dsklh3tqvq96qta.apps.googleusercontent.com")
        
        email = idinfo["email"]
        name = idinfo.get("name", "Google User")
        
        user = db.query(models.User).filter(models.User.email == email).first()
        if not user:
            user = models.User(email=email, name=name, password_hash=None)
            db.add(user)
            db.commit()
            db.refresh(user)
            
        return {"token": str(user.id), "user": {"id": user.id, "name": user.name, "email": user.email, "is_pro": bool(user.is_pro)}}
         
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid Google Token: {str(e)}")

@app.post("/api/login/")
def login(payload: LoginPayload, db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(models.User.email == payload.email).first()
    
    if payload.is_oauth:
        if not user:
            user = models.User(email=payload.email, name=payload.name or "OAuth User", password_hash=None)
            db.add(user)
            db.commit()
            db.refresh(user)
    else:
        if not user or not user.password_hash:
            raise HTTPException(status_code=401, detail="INVALID_CREDENTIALS")
        if not payload.password:
            raise HTTPException(status_code=400, detail="Missing password input")
        hashed = hashlib.sha3_512(payload.password.encode()).hexdigest()
        if user.password_hash != hashed:
            raise HTTPException(status_code=401, detail="INVALID_CREDENTIALS")

    return {"token": str(user.id), "user": {"id": user.id, "name": user.name, "email": user.email, "is_pro": bool(user.is_pro)}}

class UpgradePayload(BaseModel):
    user_id: Annotated[int, Field(description="Enter the user ID", gt=0)]

@app.post("/api/upgrade-pro/")
def upgrade_user(payload: UpgradePayload, db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(models.User.id == int(payload.user_id)).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_pro = 1
    db.commit()
    db.refresh(user)
    return {"success": True, "message": "Upgraded to Pro."}


@app.get("/api/user/{user_id}/history/")
def get_user_history(user_id: Annotated[int, Path(title='users history to analyze', gt=  0)], db: Session = Depends(database.get_db)):
    history = db.query(models.ResumeAnalysis).filter(models.ResumeAnalysis.user_id == user_id).order_by(models.ResumeAnalysis.created_at.desc()).all()
    res = []
    for h in history:
        # Heavily truncate job descriptions to keep the sidebar cards tight and premium
        raw_job = h. job_description or "General Analysis"
        job_title = (raw_job[:45] + "...") if len(raw_job) > 45 else raw_job
        date_str = str(h.created_at).split(" ")[0] if h.created_at else "Today"
        res.append({"id": h.id, "ats_score": h.ats_score, "date": date_str, "job": job_title})
    return {"history": res}

@app.get("/api/history/{history_id}")
def get_history_detail(history_id: Annotated[int, Path(title='history ID to check for resume variations', gt=0)], db: Session = Depends(database.get_db)):
    h = db.query(models.ResumeAnalysis).filter(models.ResumeAnalysis.id == history_id).first()
    if not h:
        raise HTTPException(status_code=404, detail="Analysis not found")

    # Re-extract the physical PDF text dynamically from local disk map since it saves SQL DB memory
    text = ""
    if h.blob_key:
        try:
            pdf_bytes = BlobStorage().download(h.blob_key)
            with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
                text = "\n".join(
                    page.extract_text() or ""
                    for page in pdf.pages
                )
        except FileNotFoundError:
            text = "Warning: Historical PDF is no longer available."
        except Exception as e:
            print(f"History PDF read failed for analysis {h.id}: {e}")
            text = "Warning: Historical PDF is unreadable."
    else:
        text = "Warning: No stored PDF for this analysis."

    score_val = int(h.ats_score) if str(h.ats_score).isdigit() else 0
    match_level = "High" if score_val >= 75 else ("Medium" if score_val >= 50 else "Low")

    return {
        "id": h.id,
        "job_description": h.job_description,
        "ats_score": h.ats_score,
        "ats_match_level": match_level,
        "gap_analysis": h.gap_analysis,
        "resume_text": text,
        "chat_history": h.chat_history or []
    }

@app.post("/api/analyze/")
def analyze_resume(
    job_description: str = Form(),
    file: UploadFile = File(),
    user_id: int = Form(),
    db: Session = Depends(database.get_db)
):
    if not os.environ.get("GEMINI_API_KEY"):
        raise HTTPException(
            status_code=404,
            detail="GEMINI_API_KEY is missing",
        )

    user = db.query(models.User).filter(
    models.User.id == user_id
    ).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="USER_NOT_FOUND",
        )

    analysis_count = db.query(models.ResumeAnalysis).filter(
        models.ResumeAnalysis.user_id == user_id
    ).count()

    if not bool(user.is_pro) and analysis_count >= 10:
        raise HTTPException(
            status_code=403,
            detail="FREE_TIER_LIMIT_REACHED",
        )
    
    # 1. Read PDF bytes
    pdf_bytes = file.file.read()

    if not pdf_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded PDF is empty",
        )
    # 2. Extract text without writing a temporary PDF
    try:
        with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
            text = "\n".join(
                page.extract_text() or ""
                for page in pdf.pages
            )
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="Unable to parse uploaded PDF",
        ) from exc

    # 3. Generate a unique Blob object key
    blob_key = f"resumes/{uuid4().hex}.pdf"

    # 4. Store original PDF bytes in Azure
    try:
        storage = BlobStorage()
        storage.upload(blob_key, BytesIO(pdf_bytes))
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Resume storage failed",
        ) from exc

    try:
        rag_result = utils.analyze_resume_with_rag(text, job_description)
        score = rag_result.get("ats_score", "Unknown")
        match_level = rag_result.get("ats_match_level", "Unknown")
        gaps = rag_result.get("gap_analysis", {})
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail="ANALYSIS_PIPELINE_FAILED",
            ) from e

    
    analysis = models.ResumeAnalysis(
        user_id=int(user_id),
        resume_file=blob_key,
        blob_key=blob_key,
        original_filename=file.filename,
        content_type=file.content_type,
        size_bytes=len(pdf_bytes),
        job_description=job_description,
        ats_score=score,
        gap_analysis=gaps,
    )       

    try:
        db.add(analysis)
        db.commit()
        db.refresh(analysis)
    except Exception as exc:
        db.rollback()
        # Best-effort cleanup: Blob and SQL are separate systems, so this
        # cannot be atomic. If delete also fails, the blob stays orphaned.
        try:
            BlobStorage().delete(blob_key)
        except Exception as cleanup_exc:
            print(f"ORPHAN BLOB: {blob_key} ({cleanup_exc})")
        print(f"Failed to save analysis: {exc}")
        raise HTTPException(
            status_code=500, detail="Failed to save analysis"
        ) from exc

    analysis_id = analysis.id

    return {
        "message": "Analysis successful.",
        "data": {
            "id": analysis_id,
            "ats_score": score,
            "ats_match_level": match_level,
            "gap_analysis": gaps,
            "resume_text": text
        }
    }

# Pydantic schemas forcefully type-check incoming JSONs to prevent breaks
class ChatPayload(BaseModel):
    message: Annotated[str, Field(description='Enter the message properly')]
    history: List[Dict[str, str]] = []
    context: Dict[str, Any] = {}
    user_id: Annotated[int, Field(gt= 0)]
    analysis_id: Annotated[int, Field(gt = 0, description='Ananlysis ID is generated when resume is sent to LLM')]

    @field_validator('user_id')
    @classmethod
    def validate_user_id(cls, value: int) -> int:
        if not value:
            raise ValueError("User_id cannot be blank")
            
        return value

@app.post("/api/chat/")
def chat(payload: ChatPayload, db: Session = Depends(database.get_db)):
    if not os.environ.get("GEMINI_API_KEY"):
        raise HTTPException(status_code=500, detail="Missing API Key!")
    
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_core.messages import HumanMessage, AIMessage, SystemMessage

    try:
        # LangChain integrates identically to how we handled it in Django
        llm = ChatGoogleGenerativeAI(model="gemini-2.5-flash-lite")

        sys_prompt = "You are an expert Resume Coach. Help the user improve their resume. CRITICAL RULE: You must keep your answers short, conversational, and punchy. Never exceed 3 to 4 sentences unless the user explicitly asks for a long, detailed rewrite. Do not hallucinate massive rambling lists."
        if payload.context:
            sys_prompt += f"\n\nContext from their recent resume scan:\nTarget Job: {payload.context.get('job_desc', 'N/A')}\nATS Match Level: {payload.context.get('ats_match_level', 'Unknown')}\nATS Score: {payload.context.get('ats_score', 'N/A')}/100\nMissing Keywords: {payload.context.get('gap_analysis', {}).get('missing_keywords', [])}\nSuggestions: {payload.context.get('gap_analysis', {}).get('suggestions', 'None')}\n\n[USER RESUME CONTENT]:\n{payload.context.get('resume_text', 'No resume text provided.')}"

        messages = [SystemMessage(content=sys_prompt)]
        for msg in payload.history:
            if msg.get("role") == "user":
                messages.append(HumanMessage(content=msg.get("content")))
            else:
                messages.append(AIMessage(content=msg.get("content")))

        messages.append(HumanMessage(content=payload.message))

        response = llm.invoke(messages)
        
        if payload.analysis_id:
            analysis = db.query(models.ResumeAnalysis).filter(models.ResumeAnalysis.id == payload.analysis_id).first()
            if analysis:
                new_hist = payload.history + [
                    {"role": "user", "content": payload.message},
                    {"role": "model", "content": response.content}
                ]
                analysis.chat_history = new_hist
                db.commit()

        return {"response": response.content}
    except Exception as e:
        return {"response": f"AI Studio Connection Issue: {str(e)}"}