"""Send exactly one reviewed FICS digest; only the configured QQ SMTP account."""
import base64
import email
import hashlib
import json
import os
import re
import ssl
import sys
from email import policy
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from Crypto.Cipher import AES

POINTER=Path("encrypted-input/encrypted-course-draft.json")

def stage(name):
    if not re.fullmatch(r"[a-zA-Z0-9_. -]{1,100}",name):
        raise ValueError("Invalid stage")
    print("FICS_MAIL_STAGE "+name,file=PROGRESS,flush=True)

def normalized_address(value):
    if not isinstance(value,str) or re.search(r"[\r\n]",value):
        raise ValueError("Invalid address")
    parsed=getaddresses([value])
    if len(parsed)!=1 or not parsed[0][1] or "@" not in parsed[0][1]:
        raise ValueError("Exactly one address required")
    return parsed[0][1]

def decrypt_approved(encrypted, approved):
    expected={"aes_key","recipient","subject","plain_sha256","html_sha256",
              "encrypted_sha256","course_id","sub_id","date","email_sent"}
    if set(approved)!=expected or approved["email_sent"] is not False:
        raise RuntimeError("InvalidApprovedDraft")
    if hashlib.sha256(encrypted).hexdigest()!=approved["encrypted_sha256"]:
        raise RuntimeError("CiphertextMismatch")
    obj=json.loads(encrypted)
    if obj.get("version")!=1:
        raise RuntimeError("InvalidEnvelope")
    b=lambda n:base64.b64decode(obj[n],validate=True)
    key=base64.b64decode(approved["aes_key"],validate=True)
    if len(key)!=32:
        raise RuntimeError("InvalidDraftKey")
    cipher=AES.new(key,AES.MODE_GCM,nonce=b("nonce"))
    cipher.update(b"FICS single lecture draft v1")
    p=json.loads(cipher.decrypt_and_verify(b("ciphertext"),b("tag")))
    if any(p[k]!=approved[k] for k in ("course_id","sub_id","date")):
        raise RuntimeError("DraftTargetMismatch")
    if p.get("email_sent") is not False or p.get("error_type") or not p["summary"]:
        raise RuntimeError("DraftIncompleteOrSent")
    if normalized_address(p["draft_recipient"])!=approved["recipient"]:
        raise RuntimeError("DraftRecipientMismatch")
    return p

class CheckHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.bad=False
    def handle_starttag(self,tag,attrs):
        if tag in ("script","iframe","object","embed","form","base"):
            self.bad=True
        for k,v in attrs:
            if k.lower().startswith("on") or (k.lower() in ("src","srcset") and v):
                self.bad=True

def verify_message(sender,to,message,approved,configured_sender):
    if sender!=configured_sender or to!=approved["recipient"]:
        raise RuntimeError("EnvelopeMismatch")
    msg=email.message_from_string(message,policy=policy.default)
    if len(msg.get_all("To",[]))!=1 or str(msg["To"])!=approved["recipient"]:
        raise RuntimeError("HeaderRecipientMismatch")
    if msg.get_all("Cc") or msg.get_all("Bcc") or msg.get_all("Resent-To") or msg.get_all("Resent-Cc"):
        raise RuntimeError("AdditionalRecipients")
    if normalized_address(str(msg["From"]))!=configured_sender or str(msg["Subject"])!=approved["subject"]:
        raise RuntimeError("HeaderMismatch")
    if msg.get_content_type()!="multipart/related" or len(msg.get_payload())!=1:
        raise RuntimeError("UnexpectedMailParts")
    alt=msg.get_payload()[0]
    if alt.get_content_type()!="multipart/alternative" or [x.get_content_type() for x in alt.get_payload()]!=["text/plain","text/html"]:
        raise RuntimeError("UnexpectedMailParts")
    plain=msg.get_body(preferencelist=("plain",)).get_content()
    html=msg.get_body(preferencelist=("html",)).get_content()
    h=lambda text:hashlib.sha256(text.encode("utf-8")).hexdigest()
    if h(plain)!=approved["plain_sha256"] or h(html)!=approved["html_sha256"]:
        raise RuntimeError("ReviewedBodyMismatch")
    scanner=CheckHTML()
    scanner.feed(html)
    if scanner.bad:
        raise RuntimeError("ExternalOrUnreviewedHTML")

def send_reviewed(payload,approved,real_smtp=None):
    from src.api import emailer
    em=emailer.Emailer()
    if em.host!="smtp.qq.com" or em.port!=465:
        raise RuntimeError("UnexpectedSMTPService")
    configured_sender=normalized_address(em.sender)
    if normalized_address(em.receiver)!=approved["recipient"]:
        raise RuntimeError("CurrentRecipientMismatch")
    if not em.password:
        raise RuntimeError("SMTPConfigurationMissing")
    em.receiver=approved["recipient"]
    emailer._prefetch_latex_images=lambda *a,**k:None
    emailer._fetch_latex_image=lambda *a,**k:(None,None,None)
    original=emailer.smtplib.SMTP_SSL
    actual=real_smtp or original
    flags={"attempted":False,"accepted":False}

    class GuardedSMTP:
        def __init__(self,host,port):
            if host!="smtp.qq.com" or port!=465:
                raise RuntimeError("SMTPHostMismatch")
            self.credentials=None
        def __enter__(self):return self
        def __exit__(self,*a):return False
        def login(self,sender,password):
            if sender!=configured_sender or password!=em.password:
                raise RuntimeError("SMTPConfigMismatch")
            self.credentials=sender,password
        def sendmail(self,sender,to,message):
            if flags["attempted"]:
                raise RuntimeError("OneSMTPAttemptOnly")
            verify_message(sender,to,message,approved,configured_sender)
            stage("exact approved MIME verified")
            if self.credentials is None:
                raise RuntimeError("MissingSMTPLogin")
            flags["attempted"]=True
            stage("one QQ SMTP connection")
            server=None
            try:
                server=actual("smtp.qq.com",465,timeout=30,context=ssl.create_default_context())
                server.login(*self.credentials)
                stage("SMTP DATA submission starting")
                refused=server.sendmail(sender,to,message)
                if refused:
                    raise RuntimeError("SMTPRecipientRefused")
                flags["accepted"]=True
                stage("SMTP accepted one message")
                return {}
            except Exception as exc:
                stage("SMTP attempt outcome "+type(exc).__name__)
                raise
            finally:
                if server is not None:
                    try:server.quit()
                    except Exception:
                        try:server.close()
                        except Exception:pass

    emailer.smtplib.SMTP_SSL=GuardedSMTP
    try:
        items=[{"course_title":payload["course_title"],"sub_title":payload["lecture_title"],
                "date":payload["date"],"summary":payload["summary"]}]
        result=em.send(items)
    finally:
        emailer.smtplib.SMTP_SSL=original
    if not result or not flags["accepted"]:
        raise RuntimeError("NotConfirmedSent")
    stage("complete")

def run():
    stage("begin")
    approved=json.loads(os.environ["FICS_APPROVED_MAIL"])
    payload=decrypt_approved(POINTER.read_bytes(),approved)
    stage("reviewed encrypted draft verified")
    send_reviewed(payload,approved)

if __name__=="__main__":
    PROGRESS=os.fdopen(3,"w",buffering=1)
    try:run()
    except Exception as exc:
        stage("safe failure "+type(exc).__name__)
        sys.exit(1)
