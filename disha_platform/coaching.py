"""Only display the brief's examples to explicitly eligible fictional accounts.

The catalog is isolated from free-form behavior authoring. Introducing medical
content for actual use requires clinical approval and a different source.
"""
import re
from . import records

EXAMPLES = {
    "bloat": {
        "en":"That sounds uncomfortable. The example for period-related bloating mentions jeera or saunf water. Would you like to note a question for your care team before considering either?",
        "hinglish":"Yeh uncomfortable lag raha hai. Period ke aas-paas bloating ke demo example mein jeera ya saunf water ka zikr hai. Kya care team ke liye sawaal likhna chaahengi?",
    },
    "mango": {
        "en":"The sample coaching guide describes seasonal mangoes in moderation. It doesn’t set a portion or say whether they suit you personally.",
        "hinglish":"Demo guide mein season ke aam moderation mein rakhne ki baat hai. Aapke liye sahi hain ya kitna lena hai, main confirm nahi kar sakti.",
    },
}
CAUTION = re.compile(r"\b(?:avoid|restrict\w*|reaction|intoleran\w*|pain\w*|severe|vomit\w*|fever|bleed\w*|"
                     r"swelling|swollen|sick|blood|dizz\w*|pregnan\w*|diabet\w*|kidney|not allowed|"
                     r"doctor|allerg\w*|dard|bukhar|mana kiya|दर्द|बुखार|एलर्जी)\b")
NEGATED = re.compile(r"\b(?:no|never|not|don't|do not|didn't|without|used to|nahi|nahin)\b.{0,25}"
                     r"(?:bloat|pet phool|pet ful)|(?:bloat\w*|pet phool\w*).{0,12}\b(?:nahi|nahin|anymore)\b")
OTHER = re.compile(r"\b(?:her|his|their|sister|mother|friend|daughter|wife|partner|she|they|behen|didi|usko)\b")
ACK = re.compile(r"(?:yes|sure|please|ok|okay|haan|ha|yes please|haan ji)[.! ]*")

def example(c,store,a,subject,topic,t,lang):
    key=(a.tenant_id,subject)
    if records.meal_gate(c,store,a,subject)!="eligible" or CAUTION.search(t) or OTHER.search(t):
        return None
    if store._allowed(c,a,subject,"memory"):
        from .followups import fields
        if fields(c,key)[0].get("food"):return None
    if records.flagged(c,*key,"declined_coaching"):return None
    policy,ev,_=records.resolve(c,store,*key,"coaching")
    if not policy or policy["topic"]!="fictional_examples_v1":return None
    allergy,proof,_=records.resolve(c,store,*key,"allergy")
    if not allergy or allergy["mango"]!="reviewed_for_demo":return None
    return {"act":"coaching_offer" if topic=="bloat" else "mango_check",
            "text":EXAMPLES[topic][lang],"language":lang,"evidence":ev+proof,
            "example_id":"brief."+topic+".v1","external_action":False}
