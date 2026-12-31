export async function settingsToolObservations(page){
 const response=await page.request.get(new URL('/fixture/settings-tool-observations',page.url()).href,{headers:{Authorization:'Bearer fixture-browser-control-token'}});
 if(!response.ok())throw new Error('Settings tool observations failed: '+response.status());
 return response.json();
}
