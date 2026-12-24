"""Install only the pinned public CPU model. Never send app credentials or conversation data."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import urllib.request

REVISION="761b726dd34fb83930e26aab4e9ac3899aa1fa78"
URL="https://huggingface.co/Xenova/multilingual-e5-small/resolve/"+REVISION+"/"
FILES={
    "onnx/model_quantized.onnx":(118308185,"f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"),
    "tokenizer.json":(17082730,"0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
}

def valid(path, name):
    size,digest=FILES[name]
    if not path.is_file() or path.stat().st_size!=size:return False
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()==digest

def download(folder):
    folder.mkdir(parents=True,exist_ok=True)
    for name,(size,_) in FILES.items():
        target=folder/Path(name).name
        if valid(target,name):continue
        print("Downloading verified language resources",target.name,flush=True)
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            partial=Path(tmp)/"download"
            with urllib.request.urlopen(URL+name,timeout=90) as resp,partial.open("wb") as f:
                if not resp.url.startswith("https://"):raise ValueError("Insecure model source")
                while chunk:=resp.read(1024*1024):
                    if f.tell()+len(chunk)>size:raise ValueError("Unexpected file size")
                    f.write(chunk)
            if not valid(partial,name):raise ValueError("Model file validation failed")
            os.replace(partial,target)

if __name__=="__main__":
    if len(sys.argv)!=2:sys.exit("Provide a private model cache directory")
    download(Path(sys.argv[1]))
    print("Language files verified.")
