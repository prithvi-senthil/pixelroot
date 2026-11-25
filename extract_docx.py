import sys, json, pathlib, traceback
from docx import Document

path = r'C:/Users/Admin/.gemini/antigravity/brain/19bc5c26-361b-434b-a630-4c9eac24ebd6/.user_uploaded/media_1795598512567_a9226f78.docx'
try:
    doc = Document(path)
    text = '\n'.join(p.text for p in doc.paragraphs)
    print(text)
except Exception as e:
    print('Error:', e)
