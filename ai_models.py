from datetime import datetime
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, BigInteger
from .database import Base

class AISettings(Base):
    __tablename__='sgq_ai_settings'
    id=Column(Integer,primary_key=True)
    enabled=Column(Boolean,nullable=False,default=False)
    budget=Column(BigInteger,nullable=False,default=5000000) # microdollars
    model=Column(String(40),nullable=False,default='gpt-6.1-terra')
    free_enabled=Column(Boolean,nullable=False,default=False)
    free_model=Column(String(40),nullable=False,default='gpt-5.6-terra')
    free_small_limit=Column(Integer,nullable=False,default=225000)
    free_large_limit=Column(Integer,nullable=False,default=2250000)
    free_budget=Column(BigInteger,nullable=False,default=5000000)

class AIClient(Base):
    __tablename__='sgq_ai_clients'
    org_id=Column(Integer,ForeignKey('organizations.id'),primary_key=True)
    enabled=Column(Boolean,nullable=False,default=False)
    real_allowed=Column(Boolean,nullable=False,default=False)
    consent=Column(Boolean,nullable=False,default=False)
    free_allowed=Column(Boolean,nullable=False,default=False)
    mode=Column(String(12),nullable=False,default='private')
    free_consent=Column(Boolean,nullable=False,default=False)
    quota=Column(Integer,nullable=False,default=100)
    budget=Column(BigInteger,nullable=False,default=2000000)

class AIUsage(Base):
    __tablename__='sgq_ai_usage'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    user_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    period=Column(String(7),nullable=False,index=True)
    topic=Column(String(32),nullable=False)
    model=Column(String(40),nullable=False)
    prompt_version=Column(String(20),nullable=False)
    state=Column(String(24),nullable=False,default='reserved')
    reserved=Column(BigInteger,nullable=False)
    charged=Column(BigInteger,nullable=False)
    input_tokens=Column(Integer,nullable=True)
    output_tokens=Column(Integer,nullable=True)
    mode=Column(String(12),nullable=False,default='private')
    token_reserve=Column(Integer,nullable=False,default=0)
    finished_at=Column(DateTime,nullable=True)
    error_code=Column(String(60),nullable=True)
    http_status=Column(Integer,nullable=True)
    request_id=Column(String(160),nullable=True)
    provider_id=Column(String(160),nullable=True)
    created_at=Column(DateTime,nullable=False,default=datetime.utcnow)


def migrate_ai_09921(engine):
    # Additive, idempotent migration; legacy requests remain private.
    from sqlalchemy import inspect, text
    columns={
      'sgq_ai_settings': {'free_enabled':'BOOLEAN NOT NULL DEFAULT FALSE','free_model':"VARCHAR(40) NOT NULL DEFAULT 'gpt-5.6-terra'",'free_small_limit':'INTEGER NOT NULL DEFAULT 225000','free_large_limit':'INTEGER NOT NULL DEFAULT 2250000','free_budget':'BIGINT NOT NULL DEFAULT 5000000'},
      'sgq_ai_clients': {'free_allowed':'BOOLEAN NOT NULL DEFAULT FALSE','mode':"VARCHAR(12) NOT NULL DEFAULT 'private'",'free_consent':'BOOLEAN NOT NULL DEFAULT FALSE'},
      'sgq_ai_usage': {'mode':"VARCHAR(12) NOT NULL DEFAULT 'private'",'token_reserve':'INTEGER NOT NULL DEFAULT 0','finished_at':'TIMESTAMP','error_code':'VARCHAR(60)','http_status':'INTEGER','request_id':'VARCHAR(160)'}}
    with engine.begin() as con:
        for table, specs in columns.items():
            existing={c['name'] for c in inspect(con).get_columns(table)}
            for name,ddl in specs.items():
                if name not in existing:con.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}'))
