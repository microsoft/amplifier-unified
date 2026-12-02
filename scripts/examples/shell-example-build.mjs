import {createRequire} from 'node:module';
const {build}=createRequire(new URL('../../tests/web/package.json',import.meta.url))('esbuild');
import {fileURLToPath} from 'node:url';
import {mkdir,copyFile} from 'node:fs/promises';

const root=fileURLToPath(new URL('../../',import.meta.url));
const examples=new Set(['shell-reader','shell-controls','shell-navigator']);

export async function buildShellExample(name,output){
 if(!examples.has(name))throw new Error('Unknown shell example');
 const source=root+'examples/'+name;
 const destination=output||source+'/dist';
 await mkdir(destination,{recursive:true});
 await build({entryPoints:[source+'/index.js'],outfile:destination+'/module.mjs',bundle:true,format:'esm',platform:'browser',target:'es2022',
  alias:{'@amplifier/shell-sdk':root+'packages/shell-sdk'}});
 await copyFile(source+'/manifest.json',destination+'/manifest.json');
}
