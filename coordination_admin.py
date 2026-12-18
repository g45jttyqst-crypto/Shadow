"""Read/observe/assess work coordination only. This entry never invokes a business executor."""
import argparse
from pathlib import Path
import datetime as dt
import coordination as c
import secretary as s

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',type=Path,default=s.ROOT/'config.json')
    p.add_argument('action',choices=['status','observe','assess'])
    a=p.parse_args();cfg=s.config(a.config)
    folder=Path(cfg['state_dir']);db=s.connect(folder)
    try:
        c.setup(db)
        if a.action=='observe':c.observe(db,cfg,dt.datetime.now(s.ZONE));c.write_report(db,folder,cfg)
        elif a.action=='assess':print(c.poll(db,cfg,folder,dt.datetime.now(s.ZONE),force=True))
        print(c.report(db,cfg))
    finally:db.close()
if __name__=='__main__':main()
