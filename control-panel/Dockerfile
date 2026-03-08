# Again starting from CentOS Stream 9 to stay consistent with your environment
FROM centos:stream9

# Install Python 3 and pip
RUN dnf install -y python3 python3-pip && \
    dnf clean all

# Set our working directory inside the container
WORKDIR /app

# Copy and install Python dependencies first.
# We do this before copying our code so that if we change
# our code later, Docker/Podman does not re-download packages.
COPY requirements.txt .
RUN pip3 install -r requirements.txt

# Now copy all our application files into the container
COPY . .

# Expose port 8000 - this is where our FastAPI app will listen
EXPOSE 8000

# Start the FastAPI application using uvicorn.
# uvicorn is the server that runs our FastAPI app,
# similar to how Nginx serves web pages.
# --host 0.0.0.0 means accept connections from anywhere (not just localhost)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
