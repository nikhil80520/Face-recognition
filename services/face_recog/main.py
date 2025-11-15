from fastapi import FastAPI, UploadFile, File
import requests
import threading
from pydantic import BaseModel
import base64, io, os, time
from sqlmodel import SQLModel, Field, Session, create_engine, select
import numpy as np
from typing import List
import face_recognition
from PIL import Image

app = FastAPI()

DB_PATH = 'db/face_encodings.db'
if not os.path.exists('db'):
    os.makedirs('db')

engine = create_engine(f'sqlite:///{DB_PATH}')

class Person(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    encoding: bytes
    registered_at: float

SQLModel.metadata.create_all(engine)

class RegisterRequest(BaseModel):
    name: str
    image: str  # base64

@app.post('/register')
def register(req: RegisterRequest):
    # decode image
    header, b64 = req.image.split(',', 1) if req.image.startswith('data:') else (None, req.image)
    img_bytes = base64.b64decode(b64)
    img = Image.open(io.BytesIO(img_bytes)).convert('RGB')
    arr = np.array(img)
    boxes = face_recognition.face_locations(arr)
    if not boxes:
        return {'error': 'no_face_detected'}
    encodings = face_recognition.face_encodings(arr, boxes)
    encoding = encodings[0]
    # store
    with Session(engine) as session:
        p = Person(name=req.name, encoding=encoding.tobytes(), registered_at=time.time())
        session.add(p)
        session.commit()
        session.refresh(p)
    # Notify RAG service to rebuild index (non-blocking)
    def _notify_rag():
        try:
            requests.post('http://localhost:8002/ingest', timeout=10)
        except Exception:
            pass

    try:
        threading.Thread(target=_notify_rag, daemon=True).start()
    except Exception:
        pass

    return {'id': p.id, 'name': p.name}

class RecognizeRequest(BaseModel):
    image: str

@app.post('/recognize')
def recognize(req: RecognizeRequest):
    header, b64 = req.image.split(',', 1) if req.image.startswith('data:') else (None, req.image)
    img_bytes = base64.b64decode(b64)
    img = Image.open(io.BytesIO(img_bytes)).convert('RGB')
    arr = np.array(img)
    boxes = face_recognition.face_locations(arr)
    encodings = face_recognition.face_encodings(arr, boxes)
    results = []
    with Session(engine) as session:
        people = session.exec(select(Person)).all()
        known_encs = [np.frombuffer(p.encoding) for p in people]
        for box, enc in zip(boxes, encodings):
            name = 'Unknown'
            if known_encs:
                dists = [np.linalg.norm(enc - k) for k in known_encs]
                idx = int(np.argmin(dists))
                if dists[idx] < 0.6:
                    name = people[idx].name
            results.append({'box': box, 'name': name})
    return {'results': results}

@app.get('/metadata/last')
def last_registered():
    with Session(engine) as session:
        r = session.exec(select(Person).order_by(Person.registered_at.desc()).limit(1)).first()
        if not r:
            return {'none': True}
        return {'id': r.id, 'name': r.name, 'registered_at': r.registered_at}

@app.get('/metadata/count')
def count():
    with Session(engine) as session:
        c = session.exec(select(Person)).all()
        return {'count': len(c)}
