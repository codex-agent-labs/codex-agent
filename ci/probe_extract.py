import sys,textwrap
t=open(sys.argv[1],encoding='utf-8').read(); own=t.split("      name: "+sys.argv[2]+"\n",1)[1].split("\n    - ",1)[0]
sys.stdout.write(textwrap.dedent(own.split("      run: |\n",1)[1])+'\n')
