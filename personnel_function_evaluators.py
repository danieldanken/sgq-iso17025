"""Evaluation delegation restricted to the intersection of active function, membership,
activity and individual plan. Does not grant individual supervision or authorization."""
from collections import defaultdict
from .personnel_models import (PersonnelFunctionEvaluator as Grant,
    PersonnelFunctionMembership as Membership, PersonnelFunctionTemplate as Function,
    PersonnelFunctionActivity as Link, PersonnelActivityPlan as Plan,
    LaboratoryPerson as Person, CompetencyActivity as Activity)
from sqlalchemy import or_
from .personnel_models import PersonnelFunctionResponsible, PersonnelFunctionResponsibleMulti


def active_function_ids(db,user):
    if not user.active or user.deleted_at is not None or user.role not in ('master','manager','user'):
        return set()
    org=user.org_id
    return {fid for fid, in db.query(Membership.template_id).join(Person,Person.id==Membership.person_id).join(Function,Function.id==Membership.template_id).filter(Membership.org_id==org,Membership.active_key==1,Person.org_id==org,Person.active.is_(True),Person.linked_user_id==user.id,Function.org_id==org,Function.active.is_(True)).all()}


def function_evaluation_scope(db,user,mod):
    if not user.active or user.deleted_at is not None or user.role not in ('master','manager','user') or not mod(db,user,'personnel'):
        return {}
    org=user.org_id
    role_ids=active_function_ids(db,user)
    direct=db.query(Grant.template_id).filter_by(org_id=org,user_id=user.id,active_key=1)
    via_role=db.query(PersonnelFunctionResponsible.template_id).filter(PersonnelFunctionResponsible.org_id==org,PersonnelFunctionResponsible.active_key==1,PersonnelFunctionResponsible.responsible_template_id.in_(role_ids))
    extra_roles=db.query(PersonnelFunctionResponsibleMulti.template_id).filter(PersonnelFunctionResponsibleMulti.org_id==org,PersonnelFunctionResponsibleMulti.active_key==1,PersonnelFunctionResponsibleMulti.responsible_template_id.in_(role_ids))
    pairs=(db.query(Person.id,Activity.id).select_from(Function)
      .join(Membership,Membership.template_id==Function.id)
      .join(Person,Person.id==Membership.person_id)
      .join(Link,Link.template_id==Function.id)
      .join(Activity,Activity.id==Link.activity_id)
      .join(Plan,(Plan.person_id==Person.id)&(Plan.activity_id==Activity.id))
      .filter(or_(Function.id.in_(direct),Function.id.in_(via_role),Function.id.in_(extra_roles)),
        Function.org_id==org,Function.active.is_(True),Membership.org_id==org,Membership.active_key==1,
        Person.org_id==org,Person.active.is_(True),or_(Person.linked_user_id.is_(None),Person.linked_user_id!=user.id),
        Link.org_id==org,Activity.org_id==org,Activity.active.is_(True),Plan.org_id==org,Plan.active.is_(True)).distinct().all())
    result=defaultdict(set)
    for pid,aid in pairs:result[pid].add(aid)
    return dict(result)
