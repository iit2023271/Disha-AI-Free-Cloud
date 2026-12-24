"""Handwritten synthetic records. No patient data or inferred clinical advice."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from datetime import datetime

def local_day(tz='Asia/Kolkata'):
    return datetime.now(ZoneInfo(tz)).date().isoformat()

PATIENTS = {
    'anaya': {'id':'anaya','name':'Anaya Rao (fictional)','locale':'en-IN','timezone':'Asia/Kolkata',
              'description':'Revised dinner plan · outdated summary · routine follow-up','opt_in':True,'market':'IN',
              'plan_revision':'CARE-A-12','summary_revision':'SUMMARY-A-08','dinner':'dal and rice','old_dinner':'roti',
              'price':799,'offer':'OFFER-A-03','gym':True,'allergy':False,'bloating_card':True},
    'kabir': {'id':'kabir','name':'Kabir Shah (fictional)','locale':'hi-IN','timezone':'Asia/Kolkata',
              'description':'Restricted exercise plan · recorded fruit allergy','opt_in':True,'market':'IN',
              'plan_revision':'CARE-K-06','summary_revision':'SUMMARY-K-04','dinner':'vegetable khichdi','old_dinner':'curd rice',
              'price':649,'offer':'OFFER-K-07','gym':False,'allergy':True,'bloating_card':False},
    'mira': {'id':'mira','name':'Mira Chen (fictional)','locale':'en-GB','timezone':'Europe/London',
              'description':'Unsupported market fixture · contact blocked','opt_in':True,'market':'GB',
              'plan_revision':None,'summary_revision':None,'dinner':None,'old_dinner':None,'price':None,'offer':None,
              'gym':False,'allergy':False,'bloating_card':False},
}
def public_profiles():
    return [{k:p[k] for k in ('id','name','locale','description')} for p in PATIENTS.values()]

def evidence(source, revision, subject=None, local_date=None):
    out={'source':source,'revision':revision,'synthetic':True}
    if subject:out['subject']=subject
    if local_date:out['effective_date']=local_date
    return out
