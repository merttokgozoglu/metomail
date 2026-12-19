// Copy buttons next to install commands. Nothing else runs on the page.
for (const box of document.querySelectorAll('[data-copy]')) {
  const button = box.querySelector('button')
  const command = box.querySelector('code').textContent
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(command)
      button.textContent = 'Copied'
      button.classList.add('done')
    } catch {
      button.textContent = 'Select and copy'
    }
    setTimeout(() => { button.textContent = 'Copy'; button.classList.remove('done') }, 1800)
  })
}
