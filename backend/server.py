from fastapi import FastAPI, APIRouter, HTTPException, UploadFile, File, Depends, Header
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict, EmailStr
from typing import List, Optional, Literal
import uuid
from datetime import datetime, timezone, timedelta
import bcrypt
import jwt
from PyPDF2 import PdfReader
from docx import Document
import io
from emergentintegrations.llm.chat import LlmChat, UserMessage
import json

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# JWT Configuration
JWT_SECRET = os.getenv('JWT_SECRET', 'your-secret-key-change-in-production')
JWT_ALGORITHM = 'HS256'
JWT_EXPIRATION_HOURS = 720

# LLM Configuration
EMERGENT_LLM_KEY = os.getenv('EMERGENT_LLM_KEY', '')

# Create the main app
app = FastAPI()
api_router = APIRouter(prefix="/api")

# Models
class UserSignup(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: Literal['job_seeker', 'employer']

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class User(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    email: str
    name: str
    role: str
    created_at: str

class Resume(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    user_id: str
    filename: str
    raw_text: str
    parsed_data: dict
    uploaded_at: str

class JobCreate(BaseModel):
    title: str
    company: str
    location: str
    job_type: str
    description: str
    requirements: List[str]
    salary_range: Optional[str] = None

class Job(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    employer_id: str
    title: str
    company: str
    location: str
    job_type: str
    description: str
    requirements: List[str]
    salary_range: Optional[str] = None
    created_at: str
    status: str = "active"

class JobWithMatch(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    employer_id: str
    title: str
    company: str
    location: str
    job_type: str
    description: str
    requirements: List[str]
    salary_range: Optional[str] = None
    created_at: str
    status: str
    match_score: Optional[float] = None
    match_reasons: Optional[List[str]] = None

class ApplicationCreate(BaseModel):
    job_id: str

class Application(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    job_id: str
    user_id: str
    resume_id: str
    status: str
    applied_at: str
    match_score: Optional[float] = None

# Helper Functions
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))

def create_token(user_id: str, email: str, role: str) -> str:
    payload = {
        'user_id': user_id,
        'email': email,
        'role': role,
        'exp': datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRATION_HOURS)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

def verify_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def get_current_user(authorization: str = Header(None)):
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(status_code=401, detail="Missing or invalid authorization header")
    token = authorization.replace('Bearer ', '')
    payload = verify_token(token)
    user = await db.users.find_one({'id': payload['user_id']}, {'_id': 0})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return User(**user)

def extract_text_from_pdf(file_content: bytes) -> str:
    try:
        pdf_file = io.BytesIO(file_content)
        reader = PdfReader(pdf_file)
        text = ""
        for page in reader.pages:
            text += page.extract_text()
        return text
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error reading PDF: {str(e)}")

def extract_text_from_docx(file_content: bytes) -> str:
    try:
        docx_file = io.BytesIO(file_content)
        doc = Document(docx_file)
        text = "\n".join([para.text for para in doc.paragraphs])
        return text
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error reading DOCX: {str(e)}")

async def parse_resume_with_ai(text: str) -> dict:
    try:
        chat = LlmChat(
            api_key=EMERGENT_LLM_KEY,
            session_id=f"resume-parse-{uuid.uuid4()}",
            system_message="You are an expert resume parser. Extract structured information from resumes."
        ).with_model("openai", "gpt-4o")
        
        prompt = f"""Parse the following resume and extract information in JSON format with these fields:
- name: Full name
- email: Email address
- phone: Phone number
- skills: Array of skills
- experience: Array of work experiences (each with title, company, duration, description)
- education: Array of education (each with degree, institution, year)
- summary: Brief professional summary

Resume text:
{text}

Respond ONLY with valid JSON, no additional text."""
        
        user_message = UserMessage(text=prompt)
        response = await chat.send_message(user_message)
        
        # Parse JSON response
        parsed = json.loads(response)
        return parsed
    except Exception as e:
        logging.error(f"Error parsing resume with AI: {str(e)}")
        return {
            "name": "Unknown",
            "skills": [],
            "experience": [],
            "education": [],
            "summary": "Could not parse resume"
        }

async def calculate_job_match(resume_data: dict, job: dict) -> dict:
    try:
        chat = LlmChat(
            api_key=EMERGENT_LLM_KEY,
            session_id=f"match-calc-{uuid.uuid4()}",
            system_message="You are an expert job matching AI. Analyze resumes and job descriptions to provide match scores."
        ).with_model("openai", "gpt-4o")
        
        prompt = f"""Analyze the match between this resume and job posting.

Resume:
- Skills: {', '.join(resume_data.get('skills', []))}
- Experience: {json.dumps(resume_data.get('experience', []))}
- Education: {json.dumps(resume_data.get('education', []))}
- Summary: {resume_data.get('summary', '')}

Job:
- Title: {job['title']}
- Description: {job['description']}
- Requirements: {', '.join(job['requirements'])}

Provide a JSON response with:
- match_score: Number from 0-100
- match_reasons: Array of 3-5 specific reasons for the match score
- key_strengths: Array of candidate's strengths for this role
- gaps: Array of areas where candidate may need development

Respond ONLY with valid JSON, no additional text."""
        
        user_message = UserMessage(text=prompt)
        response = await chat.send_message(user_message)
        
        return json.loads(response)
    except Exception as e:
        logging.error(f"Error calculating match: {str(e)}")
        return {
            "match_score": 50,
            "match_reasons": ["Unable to calculate detailed match"],
            "key_strengths": [],
            "gaps": []
        }

# Auth Routes
@api_router.post("/auth/signup")
async def signup(user_data: UserSignup):
    existing = await db.users.find_one({'email': user_data.email}, {'_id': 0})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    user_id = str(uuid.uuid4())
    user_doc = {
        'id': user_id,
        'email': user_data.email,
        'password': hash_password(user_data.password),
        'name': user_data.name,
        'role': user_data.role,
        'created_at': datetime.now(timezone.utc).isoformat()
    }
    
    await db.users.insert_one(user_doc)
    token = create_token(user_id, user_data.email, user_data.role)
    
    return {
        'token': token,
        'user': User(**{k: v for k, v in user_doc.items() if k != 'password'})
    }

@api_router.post("/auth/login")
async def login(credentials: UserLogin):
    user = await db.users.find_one({'email': credentials.email}, {'_id': 0})
    if not user or not verify_password(credentials.password, user['password']):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    token = create_token(user['id'], user['email'], user['role'])
    return {
        'token': token,
        'user': User(**{k: v for k, v in user.items() if k != 'password'})
    }

@api_router.get("/auth/me", response_model=User)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user

# Resume Routes
@api_router.post("/resumes/upload")
async def upload_resume(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    if current_user.role != 'job_seeker':
        raise HTTPException(status_code=403, detail="Only job seekers can upload resumes")
    
    if not file.filename.lower().endswith(('.pdf', '.docx')):
        raise HTTPException(status_code=400, detail="Only PDF and DOCX files are supported")
    
    content = await file.read()
    
    # Extract text
    if file.filename.lower().endswith('.pdf'):
        text = extract_text_from_pdf(content)
    else:
        text = extract_text_from_docx(content)
    
    # Parse with AI
    parsed_data = await parse_resume_with_ai(text)
    
    # Save to database
    resume_id = str(uuid.uuid4())
    resume_doc = {
        'id': resume_id,
        'user_id': current_user.id,
        'filename': file.filename,
        'raw_text': text,
        'parsed_data': parsed_data,
        'uploaded_at': datetime.now(timezone.utc).isoformat()
    }
    
    await db.resumes.insert_one(resume_doc)
    return Resume(**{k: v for k, v in resume_doc.items() if k != '_id'})

@api_router.get("/resumes", response_model=List[Resume])
async def get_resumes(current_user: User = Depends(get_current_user)):
    resumes = await db.resumes.find({'user_id': current_user.id}, {'_id': 0}).to_list(100)
    return [Resume(**r) for r in resumes]

# Job Routes
@api_router.post("/jobs", response_model=Job)
async def create_job(job_data: JobCreate, current_user: User = Depends(get_current_user)):
    if current_user.role != 'employer':
        raise HTTPException(status_code=403, detail="Only employers can create jobs")
    
    job_id = str(uuid.uuid4())
    job_doc = {
        'id': job_id,
        'employer_id': current_user.id,
        'title': job_data.title,
        'company': job_data.company,
        'location': job_data.location,
        'job_type': job_data.job_type,
        'description': job_data.description,
        'requirements': job_data.requirements,
        'salary_range': job_data.salary_range,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'status': 'active'
    }
    
    await db.jobs.insert_one(job_doc)
    return Job(**job_doc)

@api_router.get("/jobs", response_model=List[JobWithMatch])
async def get_jobs(current_user: User = Depends(get_current_user)):
    jobs = await db.jobs.find({'status': 'active'}, {'_id': 0}).to_list(1000)
    
    if current_user.role == 'job_seeker':
        # Get user's latest resume
        resume = await db.resumes.find_one({'user_id': current_user.id}, {'_id': 0}, sort=[('uploaded_at', -1)])
        
        if resume:
            # Calculate match scores
            jobs_with_match = []
            for job in jobs:
                match_data = await calculate_job_match(resume['parsed_data'], job)
                job['match_score'] = match_data['match_score']
                job['match_reasons'] = match_data['match_reasons']
                jobs_with_match.append(JobWithMatch(**job))
            
            # Sort by match score
            jobs_with_match.sort(key=lambda x: x.match_score or 0, reverse=True)
            return jobs_with_match
    
    return [JobWithMatch(**job) for job in jobs]

@api_router.get("/jobs/{job_id}", response_model=JobWithMatch)
async def get_job(job_id: str, current_user: User = Depends(get_current_user)):
    job = await db.jobs.find_one({'id': job_id}, {'_id': 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    if current_user.role == 'job_seeker':
        resume = await db.resumes.find_one({'user_id': current_user.id}, {'_id': 0}, sort=[('uploaded_at', -1)])
        if resume:
            match_data = await calculate_job_match(resume['parsed_data'], job)
            job['match_score'] = match_data['match_score']
            job['match_reasons'] = match_data['match_reasons']
    
    return JobWithMatch(**job)

@api_router.get("/jobs/employer/my-jobs", response_model=List[Job])
async def get_my_jobs(current_user: User = Depends(get_current_user)):
    if current_user.role != 'employer':
        raise HTTPException(status_code=403, detail="Only employers can view their jobs")
    
    jobs = await db.jobs.find({'employer_id': current_user.id}, {'_id': 0}).to_list(1000)
    return [Job(**j) for j in jobs]

# Application Routes
@api_router.post("/applications", response_model=Application)
async def apply_to_job(app_data: ApplicationCreate, current_user: User = Depends(get_current_user)):
    if current_user.role != 'job_seeker':
        raise HTTPException(status_code=403, detail="Only job seekers can apply")
    
    # Check if already applied
    existing = await db.applications.find_one({
        'job_id': app_data.job_id,
        'user_id': current_user.id
    }, {'_id': 0})
    
    if existing:
        raise HTTPException(status_code=400, detail="Already applied to this job")
    
    # Get resume
    resume = await db.resumes.find_one({'user_id': current_user.id}, {'_id': 0}, sort=[('uploaded_at', -1)])
    if not resume:
        raise HTTPException(status_code=400, detail="Please upload a resume first")
    
    # Get job for match calculation
    job = await db.jobs.find_one({'id': app_data.job_id}, {'_id': 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    match_data = await calculate_job_match(resume['parsed_data'], job)
    
    app_id = str(uuid.uuid4())
    app_doc = {
        'id': app_id,
        'job_id': app_data.job_id,
        'user_id': current_user.id,
        'resume_id': resume['id'],
        'status': 'pending',
        'applied_at': datetime.now(timezone.utc).isoformat(),
        'match_score': match_data['match_score']
    }
    
    await db.applications.insert_one(app_doc)
    return Application(**app_doc)

@api_router.get("/applications", response_model=List[dict])
async def get_applications(current_user: User = Depends(get_current_user)):
    applications = await db.applications.find({'user_id': current_user.id}, {'_id': 0}).to_list(1000)
    
    # Enrich with job details
    result = []
    for app in applications:
        job = await db.jobs.find_one({'id': app['job_id']}, {'_id': 0})
        if job:
            result.append({
                **app,
                'job': job
            })
    
    return result

@api_router.get("/applications/job/{job_id}", response_model=List[dict])
async def get_job_applications(job_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != 'employer':
        raise HTTPException(status_code=403, detail="Only employers can view applications")
    
    # Verify job belongs to employer
    job = await db.jobs.find_one({'id': job_id, 'employer_id': current_user.id}, {'_id': 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or unauthorized")
    
    applications = await db.applications.find({'job_id': job_id}, {'_id': 0}).to_list(1000)
    
    # Enrich with user and resume details
    result = []
    for app in applications:
        user = await db.users.find_one({'id': app['user_id']}, {'_id': 0, 'password': 0})
        resume = await db.resumes.find_one({'id': app['resume_id']}, {'_id': 0})
        if user and resume:
            result.append({
                **app,
                'applicant': user,
                'resume': resume
            })
    
    return result

# Include router
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()